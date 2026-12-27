#!/usr/bin/env python3
"""
dash_app.py — small Dash web app around company_growth_calc.py.

Enter a ticker (or company name) and click Generate: it renders a price
chart (with a 1D/5D/1M/3M/6M/1Y/3Y/ALL range picker, from Yahoo Finance)
above a tabbed view of the same Sales / Earnings / Equity / Cash / ROIC
growth table the CLI script writes to CSV (with a button to download that
CSV from the browser), an income-statement breakdown (Revenue through EPS,
with a trailing-twelve-months column), a balance-sheet snapshot (Cash
through Total Equity, with a most-recent-quarter column), and a cash-flow
breakdown (Net Income through Free Cash Flow, with a trailing-twelve-months
column) — each by fiscal year, with the extra column shown when SEC data
makes it computable. A second tab (Investment Manager Tracker) does the
same top-increases/decreases/all-positions breakdown for 13F filers, and a
third (Politician Tracker) does it for members of Congress' STOCK Act
disclosures, House and Senate (see congress_trades.py for that data's caveats).

USAGE
    python dash_app.py
    (then open http://127.0.0.1:8050 in a browser)

REQUIREMENTS
    pip install dash requests yfinance pdfplumber pandas openpyxl
"""

import concurrent.futures
import io
import html as html_lib
import json
import math
import os
import re
import secrets
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from xml.etree.ElementTree import ParseError as ET_ParseError

# For the "worker ready" log line at the bottom of this module -- see
# _log_slow_requests below.
_IMPORT_STARTED = time.perf_counter()

import pandas as pd
import flask
import plotly.graph_objects as go
import requests
from dash import ALL, Dash, Input, Output, State, ctx, dash_table, dcc, html, no_update
from dash.dash_table.Format import Format, Scheme, Sign
from dash.exceptions import PreventUpdate

import accounts
import cat_chat
import portfolio as portfolio_data
from fund_holdings import fetch_top_holdings
import seo_pages
import social_brief
import tracking
from smart_money import SHARE_CLASS_SUFFIX_RE, resolve_row
from company_growth_calc import (
    CompanyDataError,
    CompanyLookupError,
    NoXbrlFactsError,
    compute_dcf,
    fetch_financials,
    load_ticker_map,
    resolve_company,
    resolve_ticker_for_security,
    search_companies,
)
from stock_price import (HoldingsDataError, LIVE_RANGE_KEYS, PriceDataError, RANGE_KEYS, fetch_day_change_pcts,
                          fetch_quotes,
                          fetch_day_movers, fetch_fund_name, fetch_earnings_history, fetch_option_chain,
                          fetch_previous_close,
                          fetch_price_as_of, fetch_price_history, fetch_put_call_ratio, fetch_sp500_industry_returns, fetch_sp500_quotes,
                          fetch_sp500_stocks,
                          fetch_analyst_split, fetch_profile,
                          fetch_ticker_overview, load_options_movers, OPTIONS_MOVERS_MIN_OI,
                          us_market_session_active)
from thirteenf import (
    FilingDataError,
    ManagerLookupError,
    _top_managers_snapshot_index,
    fetch_manager_comparison,
    fetch_manager_comparison_by_cik,
    fetch_manager_comparison_for_period,
    latest_13f_filing_date,
    load_top_buys,
    manager_estimated_return_pct,
    quarter_ends_back,
    search_managers,
)
from congress_trades import (
    PoliticianDataError,
    count_recent_member_trades,
    list_all_house_members,
    list_all_senators,
    load_activity_summary_snapshot,
    load_member_positions_snapshot,
)
from president_trades import PRESIDENT_CANDIDATE
from president_trades import load_snapshot as load_president_snapshot

# One shared session across requests/users so the ticker-map cache in
# company_growth_calc.py is actually reused instead of refetched every time.
_session = requests.Session()

# Both of these lazily cache themselves in memory on first call (see
# load_ticker_map/_top_managers_snapshot_index), reading a repo-committed
# snapshot off disk -- ticker_map.json (~3MB, used by every ticker search
# suggestion) and the line offsets of thirteenf_top_managers.json (~42MB
# on disk, never loaded whole -- lookups read one manager's line at a
# time; used by the Managers tracker, the default landing view). Without this,
# that read+parse cost landed on whichever real request happened to be
# first after a deploy/restart -- e.g. a visitor's first search
# suggestion, or their first page load, sitting noticeably slower than
# every one after it. Called here (module import time, i.e. while
# gunicorn is booting the worker, before it accepts any traffic) so both
# caches are already warm by the time anyone's first request arrives.
# Broadly caught: a failure here (e.g. a missing/corrupt snapshot forcing
# a live SEC fetch that then fails) must never take down the whole app at
# startup -- worst case, it just falls back to today's cold-on-first-use
# behavior for that one cache.
try:
    load_ticker_map(_session)
    _top_managers_snapshot_index()
    load_top_buys()
except Exception:
    pass

# Same reasoning, for the sidebar search box's "Members of Congress"
# results: list_all_house_members/list_all_senators each cache their
# roster in memory on first call, but building it means live requests
# against the House/Senate disclosure sites (House: one ZIP per recent
# year; Senate: a CSRF handshake plus paginated search results) --
# several seconds of network round-trips that otherwise landed on
# whichever visitor's search happened to trigger it first. Two separate
# try/excepts, not one -- House and Senate are unrelated sites, and
# either one being briefly down shouldn't skip warming the other.
try:
    list_all_house_members(session=_session)
except Exception:
    pass
try:
    list_all_senators(session=_session)
except Exception:
    pass

# The Politicians tab's Recent Trades/Leaderboard tables read this same
# repo-committed snapshot (~800KB) on every visit -- see
# load_activity_summary_snapshot's own cache (congress_trades.py) for
# why this needed warming the same as everything else above.
try:
    load_activity_summary_snapshot()
except Exception:
    pass

# The Portfolio view's "which tracked funds hold this" index (see
# portfolio.holders_index) takes a few seconds to build from the 13F
# snapshot. Built in the background so boot isn't held up; a portfolio
# opened before it finishes just waits on the same lock. Started again in a
# forked child (gunicorn preloading on Render imports this module in the
# master, and threads don't survive a fork -- see portfolio.py's
# _reset_lock_after_fork), so the worker builds it too, not its first visitor.
def _warm_holders_index():
    threading.Thread(target=lambda: portfolio_data.holders_index(load_ticker_map(_session)),
                     daemon=True, name="holders-index-warm").start()


_warm_holders_index()
if hasattr(os, "register_at_fork"):  # POSIX only
    # Registered after portfolio.py's lock reset, so it runs after it.
    os.register_at_fork(after_in_child=_warm_holders_index)

# Fixed number of fiscal years the Financials tables (Growth Rates, Income
# Statement, Balance Sheet, Cash Flow Statement) pull — previously a user-set
# "Years" input, now fixed since 5 years covers the trend view these tables
# are for.
_FINANCIALS_YEARS = 5

DISPLAY_COLUMNS = [
    {"name": "Fiscal Year End", "id": "end"},
    {"name": "Revenue ($M)", "id": "revenue_m"},
    {"name": "Revenue Growth", "id": "revenue_growth"},
    {"name": "Net Income ($M)", "id": "net_income_m"},
    {"name": "Earnings Growth", "id": "earnings_growth"},
    {"name": "Total Equity ($M)", "id": "equity_m"},
    {"name": "Equity Growth", "id": "equity_growth"},
    {"name": "Cash & Equiv. ($M)", "id": "cash_m"},
    {"name": "Cash Growth", "id": "cash_growth"},
    {"name": "ROIC", "id": "roic"},
    {"name": "ROIC Change (pp)", "id": "roic_change"},
]

# ETFs/mutual funds don't file 10-K XBRL data, so the Financials tables
# don't apply to them -- this shows their top holdings instead (see
# _run_etf_lookup).
_HOLDINGS_PCT_FORMAT = Format(precision=2, scheme=Scheme.fixed)
HOLDINGS_COLUMNS = [
    {"name": "Symbol", "id": "symbol"},
    {"name": "Name", "id": "name"},
    {"name": "% of Fund", "id": "holding_pct", "type": "numeric", "format": _HOLDINGS_PCT_FORMAT},
    # Latest price and 1-day % move per holding (stock_price.fetch_quotes);
    # "—" for a holding Yahoo has no quote for (no ticker, foreign listing).
    {"name": "Price ($)", "id": "price", "type": "numeric",
     "format": Format(precision=2, scheme=Scheme.fixed, group=True).nully("—")},
    {"name": "1D Return (%)", "id": "day_pct", "type": "numeric",
     "format": Format(precision=2, scheme=Scheme.fixed, sign=Sign.positive).nully("—")},
]

# DCF valuation inputs (Public Company Tracker): (field, label) pairs,
# rendered as one number input per row in the left-side panel, matching
# the Investment Manager Tracker's Filters box. field becomes "dcf-{field}".
_DCF_INPUT_FIELDS = [
    ("base_fcf", "Base FCF ($M)"),
    ("growth_rate", "FCF Growth Rate (%)"),
    ("terminal_growth", "Terminal Growth Rate (%)"),
    ("discount_rate", "Discount Rate / WACC (%)"),
    ("years", "Projection Years"),
    ("net_debt", "Net Debt ($M)"),
    ("shares_out", "Diluted Shares Out. (M)"),
    ("current_price", "Current Price ($)"),
]
# The three bounded, continuously-tunable assumptions become sliders (per
# the redesign); the rest (base FCF, years, net debt, shares out, current
# price) aren't naturally bounded 0-X ranges and stay plain number inputs.
_DCF_SLIDER_FIELDS = {
    "growth_rate": {"min": 0, "max": 20, "step": 0.5},
    "discount_rate": {"min": 6, "max": 14, "step": 0.25},
    "terminal_growth": {"min": 0, "max": 4, "step": 0.25},
}


def _dcf_field_component(field, suffix):
    """update_dcf/update_dcf_2 already read/write every `dcf-{field}{suffix}`
    by its "value" prop regardless of component type, so swapping Input for
    Slider on the three fields above needs no callback changes."""
    comp_id = f"dcf-{field}{suffix}"
    bounds = _DCF_SLIDER_FIELDS.get(field)
    if bounds is None:
        return dcc.Input(id=comp_id, type="number", style=_FILTER_INPUT_STYLE)
    return dcc.Slider(
        id=comp_id, min=bounds["min"], max=bounds["max"], step=bounds["step"],
        value=bounds["min"], marks=None,
        tooltip={"placement": "bottom", "always_visible": True},
    )


# Full-strength --text (not the usual muted --body-text) -- the DCF panel's
# labels sit directly against the page's near-black card background with
# nothing else around them, where --body-text's usual grey reads as too
# low-contrast to scan quickly.
_DCF_FIELD_LABEL_STYLE = {"color": "var(--text)", "fontSize": "12px", "fontWeight": "500",
                          "display": "block", "marginBottom": "3px"}


def _dcf_field_wrapper_style(field):
    # Slider fields show a live value bubble below the track (tooltip,
    # always_visible) that needs more room than a plain number input --
    # without the extra margin here it overlaps the next field down.
    return {"marginBottom": "34px" if field in _DCF_SLIDER_FIELDS else "10px"}


def _pct(v):
    return "" if v is None else f"{v * 100:.1f}%"


def _money(v):
    return "" if v is None else f"{v:,.0f}"


def rows_to_display_records(rows):
    records = []
    for r in rows:
        records.append({
            "end": r["end"],
            "revenue_m": _money(r["revenue_m"]),
            "revenue_growth": _pct(r.get("revenue_growth")),
            "net_income_m": _money(r["net_income_m"]),
            "earnings_growth": _pct(r.get("earnings_growth")),
            "equity_m": _money(r["equity_m"]),
            "equity_growth": _pct(r.get("equity_growth")),
            "cash_m": _money(r["cash_m"]),
            "cash_growth": _pct(r.get("cash_growth")),
            "roic": _pct(r.get("roic")),
            "roic_change": _pct(r.get("roic_change")),
        })
    return records


def _fmt_big_dollars(v):
    if v is None:
        return None
    if v >= 1e12:
        return f"${v / 1e12:.2f}T"
    if v >= 1e9:
        return f"${v / 1e9:.1f}B"
    if v >= 1e6:
        return f"${v / 1e6:.0f}M"
    return f"${v:,.0f}"


def _money_abbrev(v):
    if v is None:
        return ""
    a = abs(v)
    if a >= 1e9:
        return f"{v / 1e9:.2f}B"
    if a >= 1e6:
        return f"{v / 1e6:.0f}M"
    return f"{v:,.0f}"


def _period_label(p, mrq_period=None):
    if p == "TTM":
        return "TTM"
    try:
        label = date.fromisoformat(p).strftime("%m/%d/%Y")
    except ValueError:
        return p
    return f"{label} (MRQ)" if p == mrq_period else label


def financial_table_columns(periods, mrq_period=None):
    return [{"name": "Breakdown", "id": "line"}] + \
        [{"name": _period_label(p, mrq_period), "id": p} for p in periods]


def financial_table_records(periods, line_items):
    records = []
    for label, row in line_items:
        is_eps = "EPS" in label
        rec = {"line": label}
        for p in periods:
            v = row.get(p)
            if v is None:
                rec[p] = ""
            elif is_eps:
                rec[p] = f"{v:.2f}"
            else:
                rec[p] = _money_abbrev(v)
        records.append(rec)
    return records


# Dark-card theme matching the rest of the app (_MANAGER_TABLE_BG etc.):
# vivid green/red for the up/down price line and fill -- muted status
# colors that read fine on a light card (the old _CHART_SURFACE) wash out
# against dark, so these are brighter than a typical "delta" palette.
# These stay the same in both page themes (vivid enough to read on either);
# everything else about a chart's own colors doesn't -- Plotly renders to
# SVG/canvas rather than the DOM, so it can't follow a CSS variable the way
# the rest of the page does, and needs the current theme's actual color
# picked in Python instead. See _CHART_THEMES/_chart_colors and
# toggle_theme's Input into every figure-producing callback.
_PRICE_UP_COLOR = "#4cc38a"
_PRICE_DOWN_COLOR = "#e5675a"
_CHART_THEMES = {
    "dark": {
        "surface": "#161615",
        "gridline": "#232321",
        "axis_line": "#2f2f2c",
        "muted_text": "#85837c",
        "primary_text": "#ecebe6",
        "hover_bg": "#1f1f1c",
        "halo": "rgba(255,255,255,0.35)",
        "forecast_shade": "rgba(255,255,255,0.05)",
    },
    "light": {
        "surface": "#ffffff",
        "gridline": "#eeede8",
        "axis_line": "#d6d5cf",
        "muted_text": "#6e6d66",
        "primary_text": "#1b1b19",
        "hover_bg": "#ffffff",
        "halo": "rgba(0,0,0,0.25)",
        "forecast_shade": "rgba(0,0,0,0.05)",
    },
}


def _chart_colors(theme):
    return _CHART_THEMES.get(theme, _CHART_THEMES["dark"])


_CHART_HEIGHT = 420
# The stock price chart is shorter on desktop, where the KPI tiles sit
# beside it and stretch to its height -- so the company name above, the
# chart and all eight tiles fit in one screen. Phones keep the full height.
_PRICE_CHART_HEIGHT_DESKTOP = 340


def _price_chart_height(mobile):
    return _CHART_HEIGHT if mobile else _PRICE_CHART_HEIGHT_DESKTOP
_VOLUME_COLOR = "rgba(137,135,129,0.45)"  # muted ink, translucent — a neutral
                                           # magnitude cue that doesn't compete
                                           # with the price line's up/down color


def empty_price_figure(message="Enter a ticker and click Generate to load a chart.", theme="dark", mobile=False):
    colors = _chart_colors(theme)
    fig = go.Figure()
    fig.update_layout(
        height=_price_chart_height(mobile),
        paper_bgcolor=colors["surface"],
        plot_bgcolor=colors["surface"],
        margin=dict(l=20, r=20, t=20, b=20),
        xaxis=dict(visible=False),
        yaxis=dict(visible=False),
        annotations=[dict(text=message, showarrow=False,
                           font=dict(color=colors["muted_text"], size=14))],
    )
    return fig


# Same first/last/change/hi-lo math build_price_figure computes inline for
# its own title/colors (kept separate rather than shared, so this stays a
# trivial, easily-swappable-out function and never risks the chart itself).
# Feeds the real HTML price header (see update_price_chart's extra Outputs)
# now that the price/change text moved out of the Plotly title. Also read
# straight from the client, by name, for the price-scrub feature -- see
# the "Price" trace in build_price_figure and the scrub listeners in
# custom.js -- so this shape (first/last close) needs to keep matching.
def _price_change_stats(df, baseline=None):
    """Change over the window shown -- from `baseline` when given (the 1D
    range passes the previous session's close, see _day_baseline), else from
    the window's first point."""
    closes = df["Close"]
    first, last = baseline or float(closes.iloc[0]), float(closes.iloc[-1])
    change = last - first
    pct = (change / first * 100) if first else 0.0
    lo, hi = float(closes.min()), float(closes.max())
    return {"last": last, "change": change, "pct": pct, "up": change >= 0, "lo": lo, "hi": hi}


def _price_header_texts(stats):
    """(price, change-text, change-style, high, low) for update_price_chart's
    header Outputs, from a _price_change_stats() dict."""
    color = "var(--up)" if stats["up"] else "var(--down)"
    arrow = "▲" if stats["up"] else "▼"
    sign = "+" if stats["change"] >= 0 else ""
    price_text = f"${stats['last']:,.2f}"
    change_text = f"{arrow} {sign}{stats['change']:,.2f} ({sign}{stats['pct']:.2f}%)"
    return price_text, change_text, {"color": color}, f"${stats['hi']:,.2f}", f"${stats['lo']:,.2f}"


def build_price_figure(df, ticker, range_key, theme="dark", mobile=False, baseline=None):
    """`baseline` (1D only: the previous session's close) sets the line's
    up/down color and is drawn as a dotted reference line."""
    colors = _chart_colors(theme)
    closes = df["Close"]
    volume = df["Volume"]
    # 1D carries pre-market/after-hours bars, flagged by "Extended" (see
    # stock_price.fetch_price_history). The line's up/down color follows
    # the regular session, like the header's main price does.
    extended = df["Extended"] if "Extended" in df.columns else pd.Series(False, index=df.index)
    regular_closes = closes[~extended]
    first = baseline or float(closes.iloc[0])
    last = float(closes.iloc[-1])
    up = (float(regular_closes.iloc[-1]) if len(regular_closes) else last) >= first
    color = _PRICE_UP_COLOR if up else _PRICE_DOWN_COLOR
    # A flat translucent fill read as a barely-there tint on the old light
    # card; against the dark card it needs more opacity to actually look
    # "highlighted" rather than washing out to the background color.
    fill_color = "rgba(34,197,94,0.18)" if up else "rgba(239,68,68,0.18)"

    # Zoom the price axis to the period's actual range (with a little
    # headroom) instead of anchoring at zero, so price movement is legible.
    # The fill still targets zero — it just gets clipped to this visible
    # window, which reads as "filled to the bottom of the chart."
    lo, hi = float(closes.min()), float(closes.max())
    if baseline:  # keep the previous-close line on screen after a big gap
        lo, hi = min(lo, baseline), max(hi, baseline)
    pad = (hi - lo) * 0.08 or max(hi * 0.01, 0.01)
    # With a previous-close line, extra room underneath so that line (often
    # the chart's lowest point after a gap up) clears the volume bars in
    # the bottom quarter instead of sitting among them.
    y_range = [lo - (pad * 4 if baseline else pad), hi + pad]

    # Price and volume share ONE plot area (one x-axis) rather than two
    # stacked subplots — a hover spike line only ever spans the subplot(s)
    # of the axis it's drawn on, so two separate row-panels each got their
    # own independent line instead of one shared crosshair. Volume gets its
    # own y-axis (yaxis2) overlaid on the same area, ranged tall enough that
    # its bars stay confined to roughly the bottom quarter, inset under the
    # price line — the same visual convention as most stock-chart apps.
    # Trace order controls z-order (Volume added first so Price's fill
    # draws on top of the bars); legendrank controls the unified-hover
    # tooltip's row order independently, so Price can still list first
    # there even though it's added second.
    has_volume = volume.notna().any()
    fig = go.Figure()
    if has_volume:
        vol_max = float(volume.max())
        fig.add_trace(go.Bar(
            x=volume.index, y=volume.values,
            name="Volume",
            marker=dict(color=_VOLUME_COLOR),
            yaxis="y2",
            legendrank=2,
            # Date as its own line above the volume figure -- "x unified"
            # mode doesn't reliably show its shared-x header when hover is
            # triggered programmatically (see the scrub listeners in
            # custom.js), so this bakes the date into the row itself
            # rather than depending on that.
            hovertemplate="%{x|%b %d, %Y}<br>Vol %{y:,.0f}<extra></extra>",
        ))

    fig.add_trace(go.Scatter(
        x=closes.index, y=closes.values,
        name="Price",
        mode="lines",
        line=dict(width=2, color=color, shape="linear"),
        fill="tozeroy",
        fillcolor=fill_color,
        legendrank=1,
        hovertemplate="%{y:$,.2f}<extra></extra>",
    ))
    if extended.any():
        # Pre-market/after-hours stretches: a muted line over the colored one,
        # on a lightly shaded band. Each run keeps its neighboring regular
        # bar so the muted line joins the session line without a gap.
        joined = extended | extended.shift(1, fill_value=False) | extended.shift(-1, fill_value=False)
        fig.add_trace(go.Scatter(
            x=closes.index, y=closes.where(joined).values,
            name="_extended",
            mode="lines",
            line=dict(width=2, color=colors["muted_text"]),
            hoverinfo="skip",
            showlegend=False,
        ))
        run_id = (extended != extended.shift()).cumsum()
        for _, run in closes[extended].groupby(run_id[extended]):
            fig.add_vrect(x0=run.index[0], x1=run.index[-1], fillcolor=colors["gridline"],
                          opacity=0.6, line_width=0, layer="below")

    # Live-price marker at the latest point: a solid dot plus a translucent
    # halo behind it. The halo's opacity is animated client-side (see the
    # price-pulse-interval clientside callback) to read as a pulsing "live"
    # indicator -- named traces so that callback can find them by name
    # regardless of whether the Volume trace shifts everyone's index.
    last_x = closes.index[-1]
    fig.add_trace(go.Scatter(
        x=[last_x], y=[last],
        mode="markers",
        name="_pulse_halo",
        marker=dict(size=14, color=colors["halo"]),
        hoverinfo="skip",
        showlegend=False,
    ))
    fig.add_trace(go.Scatter(
        x=[last_x], y=[last],
        mode="markers",
        name="_pulse_dot",
        marker=dict(size=8, color=colors["primary_text"], line=dict(width=1.5, color=color)),
        hoverinfo="skip",
        showlegend=False,
    ))

    if baseline:
        # Dotted previous-close line: the day's change is measured from here,
        # not from the chart's left edge (the first 5-minute bar), which on a
        # gap-up/down day can be far from it.
        fig.add_hline(y=baseline, line=dict(color=colors["muted_text"], width=1, dash="dot"),
                      annotation_text=f"Prev close ${baseline:,.2f}", annotation_position="top left",
                      annotation_font=dict(size=10, color=colors["muted_text"]),
                      annotation_bgcolor=colors["surface"])

    # A plain date axis reserves calendar-time width for days with no data
    # (weekends; overnight hours on intraday ranges), which both stretches
    # gaps into the price line and visually separates otherwise-adjacent
    # volume bars. rangebreaks removes that dead space so trading
    # days/hours sit contiguously.
    rangebreaks = [dict(bounds=["sat", "mon"])]
    # 1D is a single day (now including pre/after-hours), so it has no
    # overnight gap to remove.
    if range_key == "5D":
        rangebreaks.append(dict(bounds=[16, 9.5], pattern="hour"))  # market close -> next open, ET

    # Ticker/price/change now live in the real HTML header above the chart
    # (see update_price_chart's extra Outputs and _price_change_stats) --
    # no Plotly title here any more, both to avoid showing the same numbers
    # twice and for a quieter, less chart-junk-y look.
    fig.update_layout(
        # On mobile the price axis' tick labels are hidden below (the price
        # header above the chart already carries that number), so the left
        # margin that used to reserve room for them would just be dead
        # space -- shrinking it lets the plot itself use the full card
        # width instead of leaving a blank strip down the side.
        margin=dict(l=4, r=4, t=20, b=30) if mobile else dict(l=24, r=10, t=20, b=30),
        height=_price_chart_height(mobile),
        paper_bgcolor=colors["surface"],
        plot_bgcolor=colors["surface"],
        showlegend=False,
        hovermode="x unified",
        # On mobile, a touch-drag meant to scrub across the chart (hover
        # already shows price/volume at the cursor as it moves, via the
        # spikes below) kept triggering a click-drag zoom box instead --
        # False disables that drag-to-zoom interaction entirely. Plotly's
        # OWN hover system still only reacts to a plain mouse move though,
        # not a press-and-hold drag (the only gesture touch has), so
        # continuous hover/spikes during an actual finger-drag are driven
        # manually instead -- see the scrub listeners in custom.js, gated
        # on this same fixedrange (mobile-only) axis. Desktop keeps its
        # default (zoom) since a mouse drag there is deliberate, not an
        # incidental scroll/swipe gesture.
        dragmode=False if mobile else "zoom",
        # Without uirevision, Dash's Plotly.react treats every 15s refresh
        # (or 60s DCF price tick) as a brand-new figure and resets zoom/pan;
        # keeping it constant per ticker+range lets Plotly diff the traces
        # instead and animate between old/new points rather than popping.
        uirevision=f"{ticker}-{range_key}",
        # Read by the scrub listeners in custom.js, so the header's change
        # while scrubbing is measured from the same baseline as at rest.
        meta={"baseline": baseline},
        # Plotly's hover box defaults to a light background with dark
        # text -- fine on the old light card, unreadable-low-contrast on
        # this dark one, so it needs its own explicit theme-matched styling.
        hoverlabel=dict(bgcolor=colors["hover_bg"], bordercolor=colors["axis_line"],
                         font=dict(color=colors["primary_text"], size=12)),
        bargap=0.2,
        xaxis=dict(
            showgrid=False, showline=True, linecolor=colors["axis_line"],
            tickfont=dict(color=colors["muted_text"], size=11),
            showspikes=True, spikemode="across",
            # "cursor" positions the spike at the mouse's actual pixel
            # position, which the custom.js scrub listeners' programmatic
            # Plotly.Fx.hover() call never supplies (only a curve+point
            # index) -- Plotly silently fell back to pixel 0 for it, which
            # is why the spike only ever showed up pinned to the left
            # edge while dragging on mobile. "data" positions it at the
            # hovered POINT's own pixel position instead, which Fx.hover
            # always knows regardless of how it was triggered. Desktop
            # keeps "cursor" (a real mouse position is always available
            # there) for its smoother continuous-tracking feel.
            spikesnap="data" if mobile else "cursor",
            spikedash="dot", spikethickness=1, spikecolor=colors["muted_text"],
            rangebreaks=rangebreaks,
            # 1D: 12-hour times ("9:30 AM"). A custom format also drops
            # Plotly's own date line under the first tick -- the as-of line
            # in the price header carries the date now.
            **({"tickformat": "%-I:%M %p"} if range_key == "1D" else {}),
            # dragmode=False (below) only turns off the drag-to-zoom
            # rectangle tool -- a raw touch-drag on mobile still panned the
            # axes underneath the hover crosshair, since nothing had told
            # Plotly the range itself can't move. fixedrange locks pan/zoom
            # on this axis via any interaction (drag, scroll, pinch),
            # leaving hover/spikes as the only thing a finger-drag does.
            fixedrange=mobile,
        ),
        yaxis=dict(
            # Quiet chart: no gridlines -- the price header above now
            # carries the numbers a busier axis used to help convey. On
            # mobile the tick labels themselves go too (hover still shows
            # the exact price), freeing the width they used to reserve for
            # the chart's own plot area -- see the mobile-only margin above.
            showgrid=False, zeroline=False,
            tickfont=dict(color=colors["muted_text"], size=11),
            tickprefix="$", side="right", range=y_range, autorange=False,
            showticklabels=not mobile,
            fixedrange=mobile,
        ),
        yaxis2=dict(
            overlaying="y", side="left", showticklabels=False,
            showgrid=False, zeroline=False,
            range=[0, vol_max * 4] if has_volume else None,
            fixedrange=mobile,
        ),
    )
    return fig


# Arbitrary category colors (not the single-stock chart's up/down green/red,
# which wouldn't distinguish two tickers moving the same direction) -- a
# cool blue and a warm amber read clearly against the dark card and against
# each other.
_COMPARE_COLOR_1 = "#4A90D9"
_COMPARE_COLOR_2 = "#F2A93B"


def build_compare_price_figure(df1, ticker1, df2, ticker2, range_key, theme="dark", mobile=False):
    """Overlay both tickers' price as cumulative % change from the first
    point in range, rather than raw price -- the two are almost never
    anywhere near the same price level, so plotting raw $ would just show
    two flat-looking lines at wildly different heights instead of a
    comparable growth trend. No volume bars (would be visually messy
    overlaid for two tickers, and the point of this view is the trend, not
    the volume)."""
    colors = _chart_colors(theme)
    fig = go.Figure()

    rangebreaks = [dict(bounds=["sat", "mon"])]
    if range_key in ("1D", "5D"):
        rangebreaks.append(dict(bounds=[16, 9.5], pattern="hour"))

    for df, ticker, color in ((df1, ticker1, _COMPARE_COLOR_1), (df2, ticker2, _COMPARE_COLOR_2)):
        closes = df["Close"]
        base = float(closes.iloc[0])
        pct_series = (closes / base - 1) * 100 if base else closes * 0
        last_pct = float(pct_series.iloc[-1])
        sign = "+" if last_pct >= 0 else ""
        arrow = "▲" if last_pct >= 0 else "▼"
        # The running %-change lives in the legend label itself (Plotly
        # colors each entry to match its trace automatically) rather than
        # a separate title -- a title positioned in the same top margin as
        # a top-anchored legend fights it for space and the two overlap.
        fig.add_trace(go.Scatter(
            x=closes.index, y=pct_series.values,
            name=f"{ticker}  {arrow} {sign}{last_pct:.2f}%",
            mode="lines",
            line=dict(width=2, color=color, shape="linear"),
            hovertemplate="%{y:+.2f}%<extra>" + ticker + "</extra>",
        ))
        last_x = closes.index[-1]
        fig.add_trace(go.Scatter(
            x=[last_x], y=[last_pct],
            mode="markers",
            name=f"_pulse_dot_{ticker}",
            marker=dict(size=8, color=color, line=dict(width=1.5, color=colors["primary_text"])),
            hoverinfo="skip",
            showlegend=False,
        ))

    fig.add_hline(y=0, line=dict(color=colors["muted_text"], dash="dot", width=1))

    fig.update_layout(
        # See build_price_figure's identical mobile-only margin shrink --
        # same reasoning (no reserved axis-label space needed once the
        # labels themselves are hidden below).
        margin=dict(l=4, r=4, t=50, b=30) if mobile else dict(l=24, r=10, t=50, b=30),
        height=_price_chart_height(mobile),
        paper_bgcolor=colors["surface"],
        plot_bgcolor=colors["surface"],
        showlegend=True,
        legend=dict(orientation="h", xref="paper", x=0, y=1.12, font=dict(color=colors["primary_text"], size=14)),
        hovermode="x unified",
        # See build_price_figure's identical dragmode -- same mobile
        # accidental-zoom fix (hover/spikes during a finger-drag are
        # driven manually instead, see custom.js), same desktop behavior
        # kept as-is.
        dragmode=False if mobile else "zoom",
        uirevision=f"{ticker1}-{ticker2}-{range_key}",
        hoverlabel=dict(bgcolor=colors["hover_bg"], bordercolor=colors["axis_line"],
                         font=dict(color=colors["primary_text"], size=12)),
        xaxis=dict(
            showgrid=False, showline=True, linecolor=colors["axis_line"],
            tickfont=dict(color=colors["muted_text"], size=11),
            showspikes=True, spikemode="across",
            # See build_price_figure's identical spikesnap -- "data" on
            # mobile so the manually-triggered hover still positions the
            # spike correctly (it only knows a point index, never a real
            # cursor pixel), "cursor" kept on desktop for its smoother feel.
            spikesnap="data" if mobile else "cursor",
            spikedash="dot", spikethickness=1, spikecolor=colors["muted_text"],
            rangebreaks=rangebreaks,
            # See build_price_figure's identical fixedrange -- locks
            # pan/zoom on mobile so a finger-drag only moves the hover
            # crosshair, never the axes underneath it.
            fixedrange=mobile,
        ),
        yaxis=dict(
            showgrid=True, gridcolor=colors["gridline"], zeroline=False,
            tickfont=dict(color=colors["muted_text"], size=11),
            ticksuffix="%", side="right",
            showticklabels=not mobile,
            fixedrange=mobile,
        ),
    )
    return fig


_DCF_REVENUE_BAR_COLOR = "#7a7f87"  # neutral grey -- Revenue, historical + forecast
_DCF_FCF_BAR_COLOR = "#2874a6"      # theme blue -- FCF, historical + forecast


def build_dcf_chart(historical, base_revenue, base_fcf, growth_rate, years, theme="dark", mobile=False):
    """Grouped Revenue/FCF bars: actuals from `historical` (see
    _dcf_defaults) followed by a projection grown at `growth_rate` for
    `years` years from base_revenue/base_fcf, with the forecast region
    shaded and labeled -- both series share the one growth-rate input,
    a simplification (the FCF projection compute_dcf actually discounts
    is identical to this chart's FCF bars; the Revenue bars are for
    context only and don't otherwise feed the valuation math).
    """
    colors = _chart_colors(theme)
    years = int(years) if years else 5
    g = (growth_rate or 0) / 100.0

    hist_labels = [h["year"] for h in historical]
    hist_revenue = [h["revenue_m"] for h in historical]
    hist_fcf = [h["fcf_m"] for h in historical]

    try:
        last_year = int(hist_labels[-1])
    except (IndexError, ValueError):
        last_year = date.today().year
    forecast_labels = [str(last_year + y) for y in range(1, years + 1)]

    forecast_revenue, forecast_fcf = [], []
    rev, fcf = base_revenue, base_fcf
    for _ in range(years):
        rev = (rev * (1 + g)) if rev is not None else None
        fcf = (fcf * (1 + g)) if fcf is not None else None
        forecast_revenue.append(rev)
        forecast_fcf.append(fcf)

    all_labels = hist_labels + forecast_labels
    # $M -> $B: Plotly's default tick formatting auto-abbreviates large
    # axis values with an SI suffix (e.g. "600k"), which combined with a
    # fixed ticksuffix="M" read as the nonsensical "600kM" -- converting
    # to billions up front keeps axis/hover labels ("$600B") sane without
    # fighting that auto-formatting.
    all_revenue = [(v / 1000 if v is not None else None) for v in hist_revenue + forecast_revenue]
    all_fcf = [(v / 1000 if v is not None else None) for v in hist_fcf + forecast_fcf]

    fig = go.Figure()
    fig.add_trace(go.Bar(
        x=all_labels, y=all_revenue, name="Revenue",
        marker=dict(color=_DCF_REVENUE_BAR_COLOR),
        hovertemplate="Revenue: $%{y:,.1f}B<extra></extra>",
    ))
    fig.add_trace(go.Bar(
        x=all_labels, y=all_fcf, name="FCF",
        marker=dict(color=_DCF_FCF_BAR_COLOR),
        hovertemplate="FCF: $%{y:,.1f}B<extra></extra>",
    ))

    shapes, annotations = [], []
    if hist_labels and forecast_labels:
        split = len(hist_labels) - 0.5
        end = len(all_labels) - 0.5
        shapes.append(dict(
            type="rect", xref="x", yref="paper",
            x0=split, x1=end, y0=0, y1=1,
            fillcolor=colors["forecast_shade"], line_width=0, layer="below",
        ))
        annotations.append(dict(
            x=(split + end) / 2, y=1.04, yref="paper", xref="x",
            text="FORECAST", showarrow=False,
            font=dict(color=colors["muted_text"], size=10),
        ))

    fig.update_layout(
        barmode="group",
        height=_CHART_HEIGHT,
        paper_bgcolor=colors["surface"], plot_bgcolor=colors["surface"],
        margin=dict(l=10, r=10, t=40, b=30),
        legend=dict(orientation="h", y=1.1, x=0, font=dict(color=colors["muted_text"], size=11)),
        hoverlabel=dict(bgcolor=colors["hover_bg"], bordercolor=colors["axis_line"],
                         font=dict(color=colors["primary_text"], size=12)),
        # See build_price_figure's identical mobile dragmode/fixedrange --
        # a swipe meant to scroll the page past this chart (it's not tall
        # enough on its own to need scrubbing the way the price chart is)
        # kept triggering a drag-to-zoom box instead. Unlike the price
        # chart, nothing here drives hover manually during a press, so
        # there's no need to also strip pointer-events off the drag-catch
        # layer -- a plain tap still shows the native hover tooltip either
        # way; dragmode=False alone is enough to stop the zoom.
        dragmode=False if mobile else "zoom",
        xaxis=dict(showgrid=False, showline=True, linecolor=colors["axis_line"],
                   tickfont=dict(color=colors["muted_text"], size=11),
                   fixedrange=mobile),
        yaxis=dict(showgrid=True, gridcolor=colors["gridline"], zeroline=False,
                   tickfont=dict(color=colors["muted_text"], size=11),
                   tickprefix="$", ticksuffix="B",
                   fixedrange=mobile),
        shapes=shapes,
        annotations=annotations,
    )
    return fig


# Fixed (not var(--header)) like the Price/over-under-valuation segments'
# own colors below -- this bar's text is hardcoded white, and --header
# swings from near-black in dark mode to near-white in light mode post-
# redesign (it's now just the nav pill track color), which left "DCF
# Value" nearly illegible in light mode.
_DCF_VALUE_BAR_COLOR = "#2a2a27"


def _dcf_valuation_bar(label, value_pct, color, align="left"):
    justify = "flex-start" if align == "left" else "flex-end"
    pad_side = "paddingLeft" if align == "left" else "paddingRight"
    return html.Div(
        style={"width": f"{max(value_pct, 0):.2f}%", "backgroundColor": color,
               "display": "flex", "alignItems": "center", "justifyContent": justify,
               pad_side: "8px", "color": "#ffffff", "fontSize": "11px", "fontWeight": "700",
               "whiteSpace": "nowrap", "overflow": "hidden"},
        children=label,
    )


def build_dcf_banner(ticker, title, fair_value, current_price, growth_rate, discount_rate, terminal_growth):
    """The header card above the DCF assumptions/chart: a plain-English
    verdict sentence, the key rate assumptions, and a comparison bar
    (DCF fair value vs current price) styled after a typical broker-app
    DCF summary widget, in this app's dark theme."""
    if fair_value is None or current_price is None or not current_price:
        return [html.P("Enter the assumptions below and click Calculate to see the DCF summary.",
                        style={**_PARA_STYLE, "fontSize": "13px", "margin": "0"})]

    # Sign-safe regardless of fair_value's sign: a negative DCF fair value
    # (heavy net debt or weak FCF) means "worth less than nothing," which
    # is always maximally overvalued at any positive price -- dividing by
    # a negative fair_value in the ratio below would otherwise flip the
    # verdict to "undervalued." diff_pct itself only makes sense as a
    # percentage when fair_value is positive; None past that.
    overvalued = current_price > fair_value
    diff_pct = (current_price / fair_value - 1) * 100 if fair_value and fair_value > 0 else None
    verdict_word = "overvalued" if overvalued else "undervalued"
    verdict_color = _PRICE_DOWN_COLOR if overvalued else _PRICE_UP_COLOR
    diff_pct_label = f"{abs(diff_pct):.0f}%" if diff_pct is not None else "N/M"

    # Bar widths need a non-negative "fair value share" of the total --
    # clamp a negative fair_value to 0 just for this visualization; the $
    # figure shown elsewhere still displays the true, possibly-negative
    # DCF value.
    fair_value_for_bar = max(fair_value, 0.0)
    total = max(fair_value_for_bar, current_price, 0.01)
    dcf_pct = fair_value_for_bar / total * 100
    price_pct = current_price / total * 100

    if overvalued:
        dcf_row = html.Div(
            style={"display": "flex", "height": "28px", "borderRadius": "4px", "overflow": "hidden"},
            children=[
                _dcf_valuation_bar("DCF Value", dcf_pct, _DCF_VALUE_BAR_COLOR),
                # Just the percentage, not "OVERVALUATION 43%" -- the full
                # word doesn't reliably fit this segment's width (it's
                # sized to the valuation gap, which can be narrow), and
                # unlike "DCF Value" opposite it, a clipped label here
                # doesn't just lose context, it reads as a jumbled cut-off
                # word. Direction is already conveyed by color, and spelled
                # out in the narrative sentence above.
                _dcf_valuation_bar(diff_pct_label, 100 - dcf_pct, _PRICE_DOWN_COLOR, align="right"),
            ],
        )
        price_row = html.Div(
            style={"display": "flex", "height": "22px", "borderRadius": "4px", "overflow": "hidden",
                   "marginTop": "6px"},
            children=[_dcf_valuation_bar(f"Price  ${current_price:,.2f}", 100, "#555555")],
        )
    else:
        dcf_row = html.Div(
            style={"display": "flex", "height": "28px", "borderRadius": "4px", "overflow": "hidden"},
            children=[_dcf_valuation_bar("DCF Value", 100, _DCF_VALUE_BAR_COLOR)],
        )
        price_row = html.Div(
            style={"display": "flex", "height": "22px", "borderRadius": "4px", "overflow": "hidden",
                   "marginTop": "6px"},
            children=[
                _dcf_valuation_bar(f"Price  ${current_price:,.2f}", price_pct, "#555555"),
                _dcf_valuation_bar(diff_pct_label, 100 - price_pct, _PRICE_UP_COLOR, align="right"),
            ],
        )

    narrative = html.P(
        [
            "The DCF value for ", html.B(ticker), f" ({title}) is ",
            html.B(f"${fair_value:,.2f}"), ". Compared with the current market price of ",
            html.B(f"${current_price:,.2f}"), ", the stock appears ",
            html.B(verdict_word, style={"color": verdict_color}),
            (f" by {diff_pct_label}." if diff_pct is not None
             else " (the DCF model implies a negative fair value)."),
        ],
        style={**_PARA_STYLE, "fontSize": "14px", "lineHeight": "1.6", "margin": "0"},
    )
    assumptions = html.Ul(
        style={**_PARA_STYLE, "fontSize": "13px", "paddingLeft": "18px", "margin": "10px 0 0 0"},
        children=[
            html.Li(f"FCF Growth Rate: {growth_rate:.1f}%") if growth_rate is not None else None,
            html.Li(f"Discount Rate: {discount_rate:.1f}%") if discount_rate is not None else None,
            html.Li(f"Terminal Growth Rate: {terminal_growth:.1f}%") if terminal_growth is not None else None,
        ],
    )

    card = html.Div(
        style={"minWidth": "300px", "maxWidth": "320px", "backgroundColor": "var(--card-bg-2)",
               "borderRadius": "10px", "padding": "16px", "flex": "0 0 auto"},
        children=[
            html.Div(f"{ticker} DCF Value", style={"color": "var(--text)", "fontWeight": "700", "fontSize": "14px"}),
            html.Div("Base Case", style={"color": _BODY_TEXT_COLOR, "fontSize": "12px", "marginBottom": "8px"}),
            html.Div(f"${fair_value:,.2f}", style={"color": _HEADER_TEXT_COLOR, "fontWeight": "800",
                                                     "fontSize": "32px", "marginBottom": "16px"}),
            dcf_row,
            price_row,
        ],
    )

    return html.Div(
        style={"display": "flex", "gap": "24px", "flexWrap": "wrap", "alignItems": "flex-start"},
        children=[
            html.Div(style={"flex": "1", "minWidth": "280px"}, children=[narrative, assumptions]),
            card,
        ],
    )


# Overall page theme: dark-slate-blue-accented section headers, live
# light/dark switching via the CSS variables in assets/custom.css --
# these reference them by name rather than a literal hex so every
# element styled through them (nearly everything below) follows the
# current theme automatically, with no Python-side re-render needed.
# See the two clientside callbacks right after app.layout.
_HEADER_COLOR = "var(--header)"
# Section-heading TEXT (H3s, "DCF Assumptions"/"Filters" labels, ...) --
# deliberately NOT _HEADER_COLOR: that's a background (nav pills) that
# stays the same value in both themes, and that value as text is
# illegible against a near-black dark-mode page. See --header-text
# in assets/custom.css.
_HEADER_TEXT_COLOR = "var(--header-text)"
# The original theme-blue accent for the security/issuer identifier
# column every table highlights in its first column (ticker, issuer,
# member, line item...) -- kept blue on purpose even after the rest of
# the theme moved to grey, for a deliberate pop of color. See
# --security-text in assets/custom.css.
_SECURITY_TEXT_COLOR = "var(--security-text)"
_BODY_TEXT_COLOR = "var(--body-text)"
_HEADER_STYLE = {"color": _HEADER_TEXT_COLOR}
# Only matters once Compare mode stacks a second KPI row underneath the
# first (see stock-kpi-grid-2) -- otherwise it'd be redundant with the
# ticker/name already shown in the page's own header above the chart.
_KPI_SECTION_LABEL_STYLE = {"fontSize": "13px", "fontWeight": "700", "color": "var(--text)",
                             "marginBottom": "8px"}
# Compare mode's per-ticker label above each stacked Valuation panel --
# same look as the KPI row labels, a bit larger since it heads a much
# bigger section.
_DCF_COMPANY_LABEL_STYLE = {**_KPI_SECTION_LABEL_STYLE, "fontSize": "15px", "marginTop": "8px"}
_DCF_COMPANY_LABEL_HIDDEN_STYLE = {**_DCF_COMPANY_LABEL_STYLE, "display": "none"}
_PARA_STYLE = {"color": _BODY_TEXT_COLOR}
# Title of a scrollable summary card (Top Gainers/Losers, Recent Trades/
# Leaderboard) -- sticky so it stays put while the rows scroll beneath it.
# The card's own top padding lives here instead (the card itself has none
# on top), otherwise rows would show through that padding strip above
# the pinned title; the opaque background + zIndex keep them hidden
# underneath it, including a row's hover highlight. The negative side
# margin (matching the card's 20px side padding) stretches that
# background edge to edge, so rows scrolling up can't peek out beside it.
# Thin rule separating each tab's top summary cards from its "Look Up a
# ..." section below.
_SECTION_DIVIDER_STYLE = {"border": "none", "borderTop": "1px solid var(--border)", "margin": "48px 0 0"}
_LOOKUP_HEADING_STYLE = {**_HEADER_STYLE, "marginTop": "40px"}
_STICKY_CARD_TITLE_STYLE = {**_HEADER_STYLE, "position": "sticky", "top": "0", "zIndex": "1",
                            "backgroundColor": "var(--card-bg)", "margin": "0 -20px",
                            "padding": "16px 20px 8px"}
# DataTables keep their own light "card" background regardless of the dark
# page behind them, so their cell text needs an explicit dark color rather
# than inheriting the page's light default (which would wash out unreadable
# on the table's white cells).
_TABLE_CELL_STYLE = {"padding": "9px 12px", "fontSize": "13px", "textAlign": "right", "color": "#0b0b0b"}
# var(--table-header-bg): a near-white header row barely stood out from
# the table's white cells even in dark mode, and stood out even less
# once light mode made the page around the table light too -- darker in
# light mode specifically for that contrast (see assets/custom.css).
_TABLE_HEADER_STYLE = {"fontWeight": "500", "backgroundColor": "var(--table-header-bg)", "color": "#0b0b0b",
                       "fontSize": "11px", "textTransform": "uppercase", "letterSpacing": "0.05em"}

# Compact pill-style nav bar (fits its content instead of stretching full
# width) shared by the range picker and the statement-view tabs. Track
# color follows var(--header) -- a subtle near-bg tint in the current
# palette -- so both selected and unselected labels need to follow the
# page theme too rather than assuming a fixed dark backdrop.
_NAV_CONTAINER_STYLE = {
    "display": "inline-flex",
    "gap": "4px",
    "backgroundColor": _HEADER_COLOR,
    "padding": "3px",
    "borderRadius": "9px",
    "marginTop": "16px",
    "border": "1px solid var(--border)",
    # Harmless on desktop (nothing ever overflows there), but on a narrow
    # mobile screen a pill row with several tabs (see range-tabs' 9) can
    # still be wider than the viewport even with mobile_breakpoint=0
    # keeping it horizontal -- this lets it scroll sideways instead of
    # forcing every pill to shrink illegibly or overflowing the page.
    "maxWidth": "100%",
    "overflowX": "auto",
}
_NAV_TAB_STYLE = {
    "padding": "8px 16px",
    "border": "none",
    "borderBottom": "none",
    "borderRadius": "8px",
    "fontSize": "13px",
    "fontWeight": "500",
    "color": "var(--body-text)",
    "backgroundColor": "transparent",
    "flex": "initial",
    # Without this, a too-narrow container (e.g. range-tabs' 9 pills on a
    # phone screen) shrinks each tab below its own text+padding width
    # instead of relying on the container's overflow-x: auto to scroll --
    # the tab's own background (the selected-state highlight) shrinks to
    # match, so it ends up narrower than and misaligned with its label,
    # which is what actually overflows out past it uncontained.
    "flexShrink": "0",
}
_NAV_TAB_SELECTED_STYLE = {
    **_NAV_TAB_STYLE,
    "fontWeight": "600",
    "color": "var(--text)",
    "backgroundColor": "var(--pill-active)",
    "boxShadow": "0 1px 2px rgba(0,0,0,0.12)",
}
# Financials tabs (Growth Rates/Income/Balance/Cash Flow) don't apply to
# ETFs/funds (no 10-K data); Top Holdings only applies to funds. The
# Financials view-tabs callback toggles between these two per search.
_NAV_TAB_HIDDEN_STYLE = {"display": "none"}
# "price_only" mode (see _tab_visibility_styles): every individual tab
# above is hidden, but that alone left an empty tab bar (zero visible
# labels) with the still-selected Growth Rates tab's own empty table
# showing below it -- a blank table with no explanation. These hide the
# "Financials" header/Download-button row and the tab bar itself
# outright, in favor of a plain message in their place.
_FINANCIALS_HEADER_STYLE = {"display": "flex", "justifyContent": "space-between", "alignItems": "flex-end",
                             "marginTop": "40px", "flexWrap": "wrap", "gap": "12px"}
_FINANCIALS_HEADER_HIDDEN_STYLE = {**_FINANCIALS_HEADER_STYLE, "display": "none"}
_NO_FINANCIALS_MSG_STYLE = {"color": "var(--body-text)", "fontSize": "14px", "marginTop": "16px",
                              "display": "none"}
_NO_FINANCIALS_MSG_VISIBLE_STYLE = {**_NO_FINANCIALS_MSG_STYLE, "display": "block"}

# Live typeahead dropdown, connected visually to the search box it overlays.
# Positioning lives on the always-present outer container (shown/hidden via
# the :focus-within CSS rule in custom.css); the card look (background,
# border, shadow) lives on _SUGGESTIONS_CARD_STYLE instead, applied only to
# the inner Div the callback actually returns when there ARE matches --
# putting it on the outer container meant an empty result (no query yet,
# or no matches) still rendered as a bordered white box the instant the
# input gained focus, before any typing.
_SUGGESTIONS_CONTAINER_STYLE = {
    "position": "absolute",
    "top": "100%",
    "left": "0",
    "width": "380px",
    "zIndex": "20",
    "marginTop": "4px",
}
_SUGGESTIONS_CARD_STYLE = {
    "backgroundColor": "var(--card-bg)",
    "border": "1px solid var(--border)",
    "borderRadius": "8px",
    "boxShadow": "0 4px 12px rgba(11,11,11,0.12)",
    "overflow": "hidden",
}
_SUGGESTION_ROW_STYLE = {
    "display": "block",
    "width": "100%",
    "textAlign": "left",
    "padding": "8px 12px",
    "border": "none",
    "borderBottom": "1px solid var(--border)",
    "backgroundColor": "var(--card-bg)",
    "color": "var(--text)",
    "cursor": "pointer",
    "fontSize": "13px",
}


# News card polling (see update_news): every 2s while social_brief's
# background run is pending, giving up after 2 minutes.
_NEWS_POLL_MS = 2000
_NEWS_POLL_MAX = 60


def _financials_valuation_blocks(suffix):
    """One ticker's Financials tabs and its Valuation/DCF panel, returned
    as two separate lists of children: (financials, valuation). Built once
    for the primary ticker (suffix="") and again for the Compare panel
    (suffix="-2"); every id in here gets that suffix so both copies can
    live in the DOM at once with independent callbacks. Split in two
    because Compare mode lays them out differently -- the two tickers'
    Financials sit side by side, but each DCF panel (assumptions + chart)
    needs the full page width, so the two Valuation panels stack instead
    (see _company_tracker_children)."""
    def _dcf_row(field, label):
        # id'd so the mobile media query can place it into a specific
        # grid cell independently of its sibling fields (see
        # [id^="dcf-row-..."] in custom.css) -- desktop never applies
        # that grid, so these ids are otherwise inert there.
        return html.Div(
            id=f"dcf-row-{field}{suffix}",
            style=_dcf_field_wrapper_style(field),
            children=[
                html.Label(label, style=_DCF_FIELD_LABEL_STYLE),
                _dcf_field_component(field, suffix),
            ],
        )

    # Two sub-groups (not one flat list of children) so mobile can lay
    # them out side by side instead of one narrow column with the rest of
    # the card's width sitting empty -- see [id^="dcf-assumptions-panel"]
    # in custom.css. On desktop these two divs carry no layout style of
    # their own, so they just stack in normal block flow exactly as the
    # flat list used to, pixel-identical to before. On mobile, both
    # dissolve via display:contents and every field/header inside gets
    # explicitly placed into one of two grid columns by id, independent
    # of this Python-level grouping -- e.g. Base FCF renders here (first,
    # in this main group) for desktop, but lands in the second mobile
    # column instead, to balance the two columns' heights there (the
    # sliders in this main group run taller than the market-data group's
    # plain number inputs).
    dcf_assumptions_panel = html.Div(
        id=f"dcf-assumptions-panel{suffix}",
        style=_FILTER_PANEL_STYLE,
        children=[
            html.Div(
                id=f"dcf-assumptions-main{suffix}",
                children=[
                    html.Div("DCF Assumptions", id=f"dcf-header-assumptions{suffix}",
                              style={"color": _HEADER_TEXT_COLOR, "fontWeight": "700",
                                     "marginBottom": "10px"}),
                    *[_dcf_row(field, label) for field, label in _DCF_INPUT_FIELDS[:3]],
                    html.Div("Model Settings", id=f"dcf-header-model-settings{suffix}",
                              style={"color": _HEADER_TEXT_COLOR, "fontWeight": "700",
                                     "marginTop": "14px", "marginBottom": "10px",
                                     "borderTop": "1px solid var(--border)", "paddingTop": "12px"}),
                    *[_dcf_row(field, label) for field, label in _DCF_INPUT_FIELDS[3:5]],
                ],
            ),
            html.Div(
                id=f"dcf-market-data{suffix}",
                children=[
                    # Hidden (not removed) on mobile -- see
                    # #dcf-header-market-data in custom.css -- once this
                    # group also holds Base FCF and Projection Years (see
                    # above), "Market Data" no longer describes everything
                    # in it there. Desktop keeps the header; that grouping
                    # is untouched for desktop.
                    html.Div("Market Data", id=f"dcf-header-market-data{suffix}",
                              style={"color": _HEADER_TEXT_COLOR, "fontWeight": "700",
                                     "marginTop": "14px", "marginBottom": "10px",
                                     "borderTop": "1px solid var(--border)", "paddingTop": "12px"}),
                    *[_dcf_row(field, label) for field, label in _DCF_INPUT_FIELDS[5:]],
                    html.Button("Calculate", id=f"calculate-dcf-btn{suffix}", n_clicks=0,
                                style={"width": "100%", "fontSize": "12px"}),
                ],
            ),
        ],
    )
    dcf_chart_column = html.Div(
        # minWidth 280px, not 0: a bare flex:1 + minWidth:0 lets the
        # browser satisfy the row by shrinking this down to near-nothing
        # instead of ever wrapping it below the (fixed-width) assumptions
        # panel -- on a narrow mobile screen that squeezed the chart into
        # an illegible sliver rather than the flexWrap on the parent row
        # (see _financials_valuation_blocks' caller) actually kicking in.
        style={"flex": "1", "minWidth": "280px"},
        children=[
            # The chart itself is only built once the Valuation section is
            # opened (see _dcf_chart_view and valuation-toggle) -- a Plotly
            # chart costs real main-thread time even while hidden. update_dcf writes the figure into
            # dcf-chart-store rather than straight into the Graph, so it
            # never has to target a component that may not exist yet.
            dcc.Store(id=f"dcf-chart-store{suffix}"),
            html.Div(id=f"dcf-chart-holder{suffix}"),
            html.Details(
                style={"marginTop": "20px"},
                children=[
                    html.Summary("View Calculation", style={"color": _HEADER_TEXT_COLOR, "cursor": "pointer",
                                                              "fontSize": "13px", "fontWeight": "600"}),
                    html.Div(
                        style={"marginTop": "12px"},
                        children=[
                            dash_table.DataTable(
                                id=f"dcf-table{suffix}",
                                columns=[{"name": "Line Item", "id": "line"}],
                                data=[],
                                cell_selectable=False,
                                style_table={"overflowX": "auto", "backgroundColor": _MANAGER_TABLE_BG},
                                style_cell=_MANAGER_TABLE_CELL_STYLE,
                                style_cell_conditional=[
                                    {"if": {"column_id": "line"}, "textAlign": "left",
                                     "fontWeight": "600", "color": _SECURITY_TEXT_COLOR},
                                ],
                                style_header=_MANAGER_TABLE_HEADER_STYLE,
                                style_data={"backgroundColor": _MANAGER_TABLE_BG},
                            ),
                            html.Div(
                                style={"marginTop": "16px", "maxWidth": "420px"},
                                children=dash_table.DataTable(
                                    id=f"dcf-summary-table{suffix}",
                                    columns=[
                                        {"name": "Metric", "id": "metric"},
                                        {"name": "Value", "id": "value"},
                                    ],
                                    data=[],
                                    cell_selectable=False,
                                    style_table={"overflowX": "auto", "backgroundColor": _MANAGER_TABLE_BG},
                                    style_cell=_MANAGER_TABLE_CELL_STYLE,
                                    style_cell_conditional=[
                                        {"if": {"column_id": "metric"}, "textAlign": "left",
                                         "fontWeight": "600", "color": _SECURITY_TEXT_COLOR},
                                    ],
                                    style_header=_MANAGER_TABLE_HEADER_STYLE,
                                    style_data={"backgroundColor": _MANAGER_TABLE_BG},
                                ),
                            ),
                        ],
                    ),
                ],
            ),
        ],
    )
    dcf_row_children = [dcf_assumptions_panel, dcf_chart_column]

    return [
        # Hidden until update_news has something to show (see _news_outputs):
        # a "Loading" line while social_brief runs its ~5-20s background
        # search, then the card. Stays hidden when that finds nothing.
        html.Div(
            id=f"news-wrap{suffix}",
            style={"display": "none"},
            children=[
                html.H3("News", style={**_HEADER_STYLE, "marginBottom": "4px"}),
                html.Div(id=f"news-body{suffix}"),
                # Enabled only while a run is pending; max_intervals caps the
                # wait at 2 minutes.
                dcc.Interval(id=f"news-poll{suffix}", interval=_NEWS_POLL_MS, disabled=True,
                             max_intervals=_NEWS_POLL_MAX),
            ],
        ),
        # Hidden until update_earnings_chart finds earnings history for the
        # loaded ticker (funds and recent IPOs have none).
        html.Div(
            id=f"earnings-wrap{suffix}",
            style={"display": "none"},
            children=[
                html.H3("Earnings", style={**_HEADER_STYLE, "marginBottom": "4px"}),
                html.Div(id=f"earnings-summary{suffix}", style={**_PARA_STYLE, "fontSize": "13px"}),
                # The dcc.Graph itself is only created once there's data
                # (see _earnings_outputs) -- an empty Plotly graph still
                # costs a full Plotly render, which adds up on a phone,
                # and Compare mode's copy is usually never shown at all.
                html.Div(id=f"earnings-chart-holder{suffix}"),
            ],
        ),
        # Hidden until update_options finds listed options for the loaded
        # ticker. Like Earnings, the graphs are only created once there's
        # data to put in them.
        html.Div(
            id=f"options-wrap{suffix}",
            style={"display": "none"},
            children=[
                html.H3("Options", style={**_HEADER_STYLE, "marginBottom": "4px"}),
                html.Div(id=f"options-note{suffix}", style={**_PARA_STYLE, "fontSize": "12px", "marginBottom": "18px"}),
                # The charts in plain words (see _options_takeaways).
                html.Div(id=f"options-takeaways{suffix}",
                         style={"fontSize": "14px", "lineHeight": "1.5", "color": "var(--text)",
                                "borderLeft": f"3px solid {_DCF_FCF_BAR_COLOR}", "paddingLeft": "12px",
                                "marginBottom": "16px"}),
                # {"ticker", "theme", "mobile"} -- written by update_options
                # whenever any of them changes, so update_options_oi
                # redraws from this alone (plus the expiration picked).
                dcc.Store(id=f"options-store{suffix}"),
                html.Div(
                    style={"display": "flex", "flexWrap": "wrap", "gap": "24px", "marginTop": "8px"},
                    children=[
                        html.Div(
                            style={"flex": "1 1 380px", "minWidth": "280px"},
                            children=[
                                html.Div(
                                    style={"display": "flex", "flexWrap": "wrap", "alignItems": "center",
                                           "justifyContent": "space-between", "gap": "8px"},
                                    children=[
                                        html.Div("Open Interest by Strike",
                                                 style={"color": _HEADER_TEXT_COLOR, "fontWeight": "600",
                                                        "fontSize": "14px"}),
                                        dcc.Dropdown(id=f"options-expiry{suffix}", options=[], value=None,
                                                     clearable=False, searchable=False, placeholder="Expiration",
                                                     style={"width": "210px", "color": "var(--text)",
                                                            "fontSize": "13px"}),
                                    ],
                                ),
                                html.Div(id=f"options-oi-summary{suffix}",
                                         style={**_PARA_STYLE, "fontSize": "13px", "margin": "6px 0"}),
                                html.Div(id=f"options-oi-holder{suffix}"),
                            ],
                        ),
                        html.Div(
                            style={"flex": "1 1 380px", "minWidth": "280px"},
                            children=[
                                html.Div("Implied Volatility & Expected Move",
                                         style={"color": _HEADER_TEXT_COLOR, "fontWeight": "600",
                                                "fontSize": "14px", "lineHeight": "36px"}),
                                html.Div(id=f"options-iv-summary{suffix}",
                                         style={**_PARA_STYLE, "fontSize": "13px", "margin": "6px 0"}),
                                html.Div(id=f"options-iv-holder{suffix}"),
                            ],
                        ),
                    ],
                ),
            ],
        ),
        html.Div(
            id=f"financials-header{suffix}",
            style=_FINANCIALS_HEADER_STYLE,
            children=[
                html.H3("Financials", style=_HEADER_STYLE),
                html.Button("Download Excel", id=f"download-btn{suffix}", n_clicks=0, disabled=True),
            ],
        ),
        # Shown instead of the Financials header/tabs above (see
        # _tab_visibility_styles' "price_only" mode) for a filer with
        # nothing to drive the financials tables or the DCF with -- a
        # company/politician-row click used to just leave the Growth
        # Rates tab's own table empty with no explanation.
        html.Div("No financials data available for this company.",
                 id=f"no-financials-msg{suffix}", style=_NO_FINANCIALS_MSG_STYLE),
        dcc.Download(id=f"download-csv{suffix}"),
        dcc.Tabs(
            id=f"view-tabs{suffix}",
            value="growth",
            # 0: never auto-collapse into Dash's own vertical/dropdown
            # mobile layout -- these pill navs have their own theming and
            # (via the shared #range-tabs mobile CSS rule / flexWrap) their
            # own wrapping behavior on narrow screens instead.
            mobile_breakpoint=0,
            style=_NAV_CONTAINER_STYLE,
            children=[
                dcc.Tab(
                    id=f"growth-tab{suffix}",
                    label="Growth Rates",
                    value="growth",
                    style=_NAV_TAB_STYLE,
                    selected_style=_NAV_TAB_SELECTED_STYLE,
                    children=html.Div(
                        dash_table.DataTable(
                            id=f"results-table{suffix}",
                            columns=DISPLAY_COLUMNS,
                            data=[],
                            cell_selectable=False,
                            style_cell_conditional=[
                                {"if": {"column_id": "end"}, "textAlign": "left", "color": _SECURITY_TEXT_COLOR},
                            ],
                            **_FINANCIALS_TABLE_STYLE,
                        ),
                        style={"marginTop": "16px"},
                    ),
                ),
                dcc.Tab(
                    id=f"income-tab{suffix}",
                    label="Income Statement",
                    value="income",
                    style=_NAV_TAB_STYLE,
                    selected_style=_NAV_TAB_SELECTED_STYLE,
                    children=html.Div(
                        dash_table.DataTable(
                            id=f"income-statement-table{suffix}",
                            columns=[{"name": "Breakdown", "id": "line"}],
                            data=[],
                            cell_selectable=False,
                            style_cell_conditional=[
                                {"if": {"column_id": "line"}, "textAlign": "left", "fontWeight": "600",
                                 "color": _SECURITY_TEXT_COLOR},
                            ],
                            **_FINANCIALS_TABLE_STYLE,
                        ),
                        style={"marginTop": "16px"},
                    ),
                ),
                dcc.Tab(
                    id=f"balance-tab{suffix}",
                    label="Balance Sheet",
                    value="balance",
                    style=_NAV_TAB_STYLE,
                    selected_style=_NAV_TAB_SELECTED_STYLE,
                    children=html.Div(
                        dash_table.DataTable(
                            id=f"balance-sheet-table{suffix}",
                            columns=[{"name": "Breakdown", "id": "line"}],
                            data=[],
                            cell_selectable=False,
                            style_cell_conditional=[
                                {"if": {"column_id": "line"}, "textAlign": "left", "fontWeight": "600",
                                 "color": _SECURITY_TEXT_COLOR},
                            ],
                            **_FINANCIALS_TABLE_STYLE,
                        ),
                        style={"marginTop": "16px"},
                    ),
                ),
                dcc.Tab(
                    id=f"cashflow-tab{suffix}",
                    label="Cash Flow Statement",
                    value="cashflow",
                    style=_NAV_TAB_STYLE,
                    selected_style=_NAV_TAB_SELECTED_STYLE,
                    children=html.Div(
                        dash_table.DataTable(
                            id=f"cash-flow-table{suffix}",
                            columns=[{"name": "Breakdown", "id": "line"}],
                            data=[],
                            cell_selectable=False,
                            style_cell_conditional=[
                                {"if": {"column_id": "line"}, "textAlign": "left", "fontWeight": "600",
                                 "color": _SECURITY_TEXT_COLOR},
                            ],
                            **_FINANCIALS_TABLE_STYLE,
                        ),
                        style={"marginTop": "16px"},
                    ),
                ),
                dcc.Tab(
                    id=f"holdings-tab{suffix}",
                    label="Top Holdings",
                    value="holdings",
                    style=_NAV_TAB_STYLE,
                    selected_style=_NAV_TAB_SELECTED_STYLE,
                    children=html.Div(
                        # No leading explanatory paragraph here (unlike an
                        # earlier version) -- every tab's content is just
                        # its DataTable now, so all 5 tabs' wrapper divs are
                        # the same height and the primary/compare panels'
                        # Valuation sections below stay aligned regardless
                        # of which tab happens to be active. The Symbol
                        # column's underline+pointer-cursor styling already
                        # signals it's clickable.
                        dash_table.DataTable(
                                id=f"holdings-table{suffix}",
                                columns=HOLDINGS_COLUMNS,
                                data=[],
                                cell_selectable=True,
                                style_cell_conditional=[
                                    {"if": {"column_id": "symbol"}, "textAlign": "left",
                                     "fontWeight": "600", "color": _SECURITY_TEXT_COLOR,
                                     "cursor": "pointer", "textDecoration": "underline"},
                                    {"if": {"column_id": "name"}, "textAlign": "left"},
                                ],
                                style_data_conditional=[
                                    {"if": {"filter_query": "{day_pct} > 0", "column_id": "day_pct"},
                                     "color": "var(--up)"},
                                    {"if": {"filter_query": "{day_pct} < 0", "column_id": "day_pct"},
                                     "color": "var(--down)"},
                                ],
                                # DataTable auto-prefixes each selector here with the
                                # table's own id, so it's omitted below (adding it
                                # ourselves double-prefixes to e.g. "#holdings-table
                                # #holdings-table ...", which can never match since
                                # that id is only on one element).
                                css=[
                                    {"selector": 'td[data-dash-column="symbol"]:hover',
                                     "rule": "color: var(--text) !important; text-decoration: underline;"},
                                    # DataTable's built-in active/selected-cell
                                    # highlight (a hotpink border + reddish fill) is
                                    # meant for selecting/copying data, not a
                                    # click-to-navigate ticker link. Rather than
                                    # override just the cell--selected/focused
                                    # classes -- the selection rectangle also tints
                                    # individual border sides on neighboring cells --
                                    # force every cell's colors back to normal
                                    # unconditionally; harmless since that's already
                                    # their non-selected appearance.
                                    {"selector": "td.dash-cell",
                                     "rule": f"background-color: {_MANAGER_TABLE_BG} !important; "
                                             "border-color: var(--border) !important; "
                                             "outline-color: var(--border) !important;"},
                                    # style_cell_conditional only passes through a
                                    # fixed set of known style keys and silently drops
                                    # anything else, so this needs the raw-CSS route
                                    # instead -- without it the browser's default
                                    # skip-ink trimming makes the underline nearly
                                    # vanish under some tickers.
                                    {"selector": 'td[data-dash-column="symbol"]',
                                     "rule": "text-decoration-skip-ink: none !important;"},
                                ],
                                **_FINANCIALS_TABLE_STYLE,
                            ),
                        style={"marginTop": "16px"},
                    ),
                ),
            ],
        ),
    ], [
        # Wrapped (not just the section's own contents) so a fund/ETF ticker
        # -- no cash flows of its own to project, an operating-company DCF
        # is meaningless for it -- can hide the whole thing in one shot via
        # _tab_visibility_styles' dcf_wrap_style, the same is_fund switch
        # that already toggles the Financials/Holdings tabs above.
        html.Div(
            id=f"dcf-wrap{suffix}",
            children=[
                # Section heading + description only once, on the primary panel
                # -- in Compare mode the second panel stacks right below it
                # (see _company_tracker_children) under the same heading.
                # The whole section starts collapsed to just this heading,
                # opened by valuation-toggle -- the clientside callbacks
                # after _dcf_chart_view show/hide dcf-body below.
                # dcf-wrap itself isn't toggled since generate already uses
                # its style to hide the whole section for funds.
                *([
                    html.Div(
                        style={"display": "flex", "alignItems": "center", "gap": "10px", "marginTop": "40px"},
                        children=[
                            html.H3("Valuation", style={**_HEADER_STYLE, "margin": "0"}),
                            html.Button("+", id="valuation-toggle", n_clicks=0, className="section-toggle",
                                        title="Show valuation"),
                        ],
                    ),
                ] if suffix == "" else []),
                # "TICKER — Company" label so the two stacked panels are
                # distinguishable in Compare mode -- filled in by
                # update_company_overview/_2 (same text as the KPI row
                # label), shown only in Compare mode (render_compare_mode).
                # The "-2" copy is only ever built once Compare mode is on
                # (see build_compare_panels), so it starts out visible.
                dcc.Interval(id=f"dcf-price-refresh{suffix}", interval=60000, n_intervals=0),
                html.Div(id=f"dcf-body{suffix}", style={"display": "none"}, children=[
                *([
                    html.P("A simple discounted cash flow model: projects Free Cash Flow forward at the "
                           "growth rate below, discounts each year back to present value, and adds a "
                           "discounted terminal value to estimate Enterprise and per-share fair value. "
                           "Inputs default from the company's own financials (where available) but are "
                           "yours to adjust — click Calculate to re-run with your changes.",
                           style={**_PARA_STYLE, "fontSize": "13px", "marginTop": "8px"}),
                ] if suffix == "" else []),
                html.Div(id=f"dcf-company-label{suffix}",
                         style=_DCF_COMPANY_LABEL_STYLE if suffix else _DCF_COMPANY_LABEL_HIDDEN_STYLE),
                # One shared Loading boundary around the banner, the assumptions
                # panel/chart, AND dcf-defaults-store itself (a non-visual Store,
                # but still a descendant here) -- so Dash's loading-state tracking
                # picks up generate's own in-flight status too (it Outputs
                # dcf-defaults-store.data), not just update_dcf's. Without that,
                # the spinner only ever covered update_dcf's own fast,
                # pure-computation run, never the slower live SEC fetches in
                # generate that precede it -- so on first load (or any fresh
                # ticker) the sliders would sit at their placeholder min-bound
                # value (0%, 6%, 0%) for however long those fetches took, reading
                # as "this didn't load" rather than "still loading."
                dcc.Loading(
                    custom_spinner=html.Div(className="spinner"),
                    children=[
                        html.Div(
                            id=f"dcf-banner{suffix}",
                            style={"backgroundColor": _MANAGER_TABLE_BG, "borderRadius": "10px",
                                   "padding": "20px", "marginTop": "8px"},
                        ),
                        html.Div(
                            style={"display": "flex", "flexWrap": "wrap", "gap": "16px", "alignItems": "flex-start",
                                   "marginTop": "16px"},
                            children=dcf_row_children,
                        ),
                        dcc.Store(id=f"dcf-defaults-store{suffix}", data=None),
                    ],
                ),
                ]),
            ],
        ),
    ]


def _movers_mode_toggle(toggle_id):
    """The "Rank by Price | Call/Put Ratio" pill toggle above the movers
    cards -- same pills as the Managers tab's Top Buys "Sort by". One toggle
    drives both cards (see switch_movers_mode). persistence keeps the last
    choice in localStorage, so the tab reopens in it. The panel skeleton
    shows an inert copy (toggle_id None, nothing selected) so the cards
    don't jump down when the real panel lands."""
    pill = {**_NAV_TAB_STYLE, "padding": "6px 12px", "fontSize": "12px"}
    selected = {**_NAV_TAB_SELECTED_STYLE, "padding": "6px 12px", "fontSize": "12px"}
    tabs_kwargs = {"id": toggle_id, "value": "price", "persistence": True, "persistence_type": "local"}         if toggle_id else {"value": None}
    return html.Div(
        className="movers-mode-row",
        style={"display": "flex", "justifyContent": "flex-end", "alignItems": "center", "gap": "8px",
               "marginBottom": "12px"},
        children=[
            html.Span("Rank by", style={"fontSize": "12px", "color": "var(--body-text)"}),
            dcc.Tabs(
                mobile_breakpoint=0,
                style={**_NAV_CONTAINER_STYLE, "marginTop": "0"},
                children=[dcc.Tab(label=label, value=mode, style=pill, selected_style=selected)
                          for mode, (label, _gainers_title, _losers_title) in _MOVERS_MODES.items()],
                **tabs_kwargs,
            ),
        ],
    )


def _movers_card(title, container_id, title_id=None):
    # Same scrollable-card shell as the Politicians tab's Recent Trades/
    # Leaderboard (see _politician_tracker_children) -- the
    # movers-scroll-poll clientside callbacks below rely on the container's
    # parentElement being this card's own overflowY:auto div.
    #
    # Each card gets its own dcc.Loading (not one around both), so only the
    # card whose rows are loading shows a spinner -- pinned to that card's
    # bottom center by .movers-loading in custom.css, where a scroll-
    # triggered "load more" adds rows. The Loading's own wrapper, not the
    # card, is the positioning box: the card scrolls, and a spinner inside
    # it would scroll away with the rows. overlay_style: same override as
    # the Politicians tab's Recent Trades/Leaderboard, keeping already-
    # visible rows from blacking out on every load-more.
    return dcc.Loading(
        custom_spinner=html.Div(className="spinner"),
        overlay_style={"visibility": "visible"},
        parent_className="movers-loading",
        parent_style={"flex": "1 1 420px", "minWidth": "0"},
        children=html.Div(
            style={"backgroundColor": "var(--card-bg)", "border": "1px solid var(--border)",
                   "borderRadius": "14px", "padding": "0 20px 16px", "maxHeight": "480px",
                   "overflowY": "auto"},
            children=[
                html.H3(title, id=title_id, style=_STICKY_CARD_TITLE_STYLE),
                html.Div(id=container_id),
            ],
        ),
    )


_OVERVIEW_CARD_STYLE = {"backgroundColor": "var(--card-bg)", "border": "1px solid var(--border)",
                        "borderRadius": "14px", "padding": "16px 20px", "marginTop": "16px", "marginBottom": "24px"}
_OVERVIEW_LABEL = "Daily Overview:"
_HEATMAP_CARD_STYLE = {"backgroundColor": "var(--card-bg)", "border": "1px solid var(--border)",
                       "borderRadius": "14px", "padding": "0 20px 16px", "marginTop": "48px"}
_HEATMAP_TITLE = "Today's Return by S&P 500 Industry"
# Below this, an "industry" is mostly one company's own news -- unless it's
# too big a part of the index to leave out (Apple alone is Consumer Electronics).
_INDUSTRY_MIN_STOCKS = 3
_INDUSTRY_EXEMPT_WEIGHT_PCT = 0.5
_HEATMAP_NOTE = ("Each tile is an industry, sized by its share of the index's float-adjusted market cap. "
                 "Color and % show the average return of its stocks today, weighted the same way. "
                 f"Industries with fewer than {_INDUSTRY_MIN_STOCKS} stocks aren't shown unless they're "
                 f"at least {_INDUSTRY_EXEMPT_WEIGHT_PCT}% of the index.")


# Ticker bar above the overview: one view per group, slid through in turn by
# custom.js. Sector names are GICS's; each maps to the Yahoo sector our
# constituents snapshot uses for it.
_TICKER_MAG7 = ("AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA")
# Must match stock_price.SP500_EXTRA_SYMBOLS, which is what gets quoted.
_TICKER_COMMODITIES = (("Oil", "USO"), ("Natural Gas", "UNG"), ("Gold", "GLD"), ("Silver", "SLV"),
                       ("Copper", "CPER"))
_TICKER_SECTORS = (
    ("Information Technology", "Technology"),
    ("Financials", "Financial Services"),
    ("Health Care", "Healthcare"),
    ("Consumer Discretionary", "Consumer Cyclical"),
    ("Communication Services", "Communication Services"),
    ("Industrials", "Industrials"),
    ("Consumer Staples", "Consumer Defensive"),
    ("Energy", "Energy"),
    ("Utilities", "Utilities"),
    ("Real Estate", "Real Estate"),
)
_TICKER_STOCKS_PER_SECTOR = 7


def _market_ticker_bar():
    # load_day_movers fills the store, and custom.js builds the bar from it.
    return html.Div(id="market-ticker", className="market-ticker",
                    children=[dcc.Store(id="market-ticker-data"), html.Div(id="market-ticker-container")])


def _overview_card():
    # Filled by load_day_movers, from the same data as the cards below it.
    return html.Div(
        id="market-overview-card",
        style=_OVERVIEW_CARD_STYLE,
        children=dcc.Loading(
            custom_spinner=html.Div(className="spinner"),
            overlay_style={"visibility": "visible"},
            children=html.Div(id="market-overview-container", className="market-overview-body"),
        ),
    )


def _heatmap_heading(toggle):
    return html.Div(style={"display": "flex", "alignItems": "center", "gap": "10px", "paddingTop": "16px"},
                    children=[html.H3(_HEATMAP_TITLE, style={**_HEADER_STYLE, "margin": "0"}), toggle])


_INDUSTRY_STOCKS_PAGE_SIZE = 20  # rows built per page; the card shows ~10 before scrolling
_INDUSTRY_STOCKS_ALL_TITLE = "1 Day Return by Industry"
_INDUSTRY_STOCKS_HINT = "Click an industry above to list its S&P 500 stocks."
# (record key, header label, extra class) per sortable column, in table order.
_INDUSTRY_STOCK_COLUMNS = (
    ("symbol", "Ticker", ""),
    ("name", "Company", ""),
    ("market_cap", "Mkt Cap", "num"),
    ("shares_outstanding", "Shares Out", "num industry-col-shares"),
    ("change_pct", "Today", "num"),
)
_INDUSTRY_TEXT_COLUMNS = {"symbol", "name"}
_INDUSTRY_STOCKS_DEFAULT_SORT = {"col": "market_cap", "desc": True}


def _industry_sort_label(col, label, sort):
    if sort.get("col") != col:
        return label
    return f"{label} {'▼' if sort.get('desc') else '▲'}"


def _sort_industry_records(records, sort):
    """`records` ordered by sort's column; rows missing that value go last
    either way."""
    col, desc = sort.get("col", "market_cap"), bool(sort.get("desc"))
    present = [r for r in records if r.get(col) is not None]
    missing = [r for r in records if r.get(col) is None]
    key = (lambda r: str(r[col]).lower()) if col in _INDUSTRY_TEXT_COLUMNS else (lambda r: r[col])
    return sorted(present, key=key, reverse=desc) + missing


def _industry_stocks_table():
    """Below the heatmap: the S&P 500's stocks, largest first -- or, once an
    industry tile is clicked (custom.js's renderSp500Heatmap sets
    sp500-industry-selected), just that industry's. Rows come in pages as the
    card scrolls, like the movers cards; see load_industry_stocks."""
    return html.Div(
        className="industry-stocks",
        children=[
            dcc.Store(id="sp500-industry-selected", data=None),
            dcc.Store(id="industry-stocks-records", data=[]),
            dcc.Store(id="industry-stocks-visible-count", data=_INDUSTRY_STOCKS_PAGE_SIZE),
            dcc.Store(id="industry-stocks-sort", data=_INDUSTRY_STOCKS_DEFAULT_SORT),
            dcc.Interval(id="industry-stocks-scroll-poll", interval=1200, n_intervals=0),
            html.Div(
                className="industry-stocks-head",
                children=[
                    html.Div([html.Span(_INDUSTRY_STOCKS_ALL_TITLE, id="industry-stocks-title",
                                        className="industry-stocks-title"),
                              html.Span(_INDUSTRY_STOCKS_HINT, id="industry-stocks-subtitle",
                                        className="industry-stocks-subtitle")]),
                    html.Button("Show all", id="industry-stocks-clear", n_clicks=0,
                                className="industry-stocks-clear", style={"display": "none"}),
                ],
            ),
            # Same spinner as the movers cards (see _movers_card): pinned to
            # the table's bottom center by .movers-loading in custom.css while
            # rows load, e.g. the next page as it scrolls. The Loading's own
            # wrapper, not the scroller, positions it, so it doesn't scroll
            # away with the rows; overlay_style keeps the rows already shown
            # from blacking out meanwhile.
            dcc.Loading(
                custom_spinner=html.Div(className="spinner"),
                overlay_style={"visibility": "visible"},
                parent_className="movers-loading",
                children=html.Div(
                    className="industry-stocks-scroller",
                    children=[
                        # Each header sorts by its column (change_industry_sort).
                        html.Div(className="industry-row industry-row-head",
                                 children=[*(html.Button(_industry_sort_label(col, label, _INDUSTRY_STOCKS_DEFAULT_SORT),
                                                         id={"type": "industry-sort", "col": col}, n_clicks=0,
                                                         className=f"industry-sort {extra}".strip(),
                                                         title=f"Sort by {label}")
                                             for col, label, extra in _INDUSTRY_STOCK_COLUMNS),
                                           html.Span("")]),
                        html.Div(id="industry-stocks-container"),
                    ],
                ),
            ),
        ],
    )


def _heatmap_card():
    # Starts collapsed to its heading: heatmap-toggle opens it, and custom.js
    # only builds the map while it's open. load_day_movers fills the store
    # either way, since the ticker bar's quotes come from the same request.
    # Same dcc.Loading spinner as the movers cards, centered here since the
    # map doesn't grow.
    return html.Div(
        className="heatmap-card",
        style=_HEATMAP_CARD_STYLE,
        children=[
            _heatmap_heading(html.Button("+", id="heatmap-toggle", n_clicks=0, className="section-toggle",
                                         title="Show heatmap")),
            html.Div(id="heatmap-body-wrap", style={"display": "none"}, children=[
                html.Div(
                    className="heatmap-card-head",
                    children=[
                        html.P(_HEATMAP_NOTE, style={**_PARA_STYLE, "fontSize": "13px", "margin": "0"}),
                        html.Div(
                            className="heatmap-legend",
                            children=[html.Span(f"-{_HEATMAP_COLOR_LIMIT}%"), html.Div(className="heatmap-legend-bar"),
                                      html.Span(f"+{_HEATMAP_COLOR_LIMIT}%")],
                        ),
                    ],
                ),
                dcc.Loading(
                    custom_spinner=html.Div(className="spinner"),
                    overlay_style={"visibility": "visible"},
                    children=[dcc.Store(id="sp500-heatmap-data"),
                              html.Div(id="sp500-heatmap-container", className="heatmap-body")],
                ),
                _industry_stocks_table(),
            ]),
        ],
    )


def _section_loading_overlay(overlay_id):
    """A spinner covering one section of the Companies tab while a newly
    picked stock's data for it loads -- shown/hidden by the
    section-spinner callbacks (_SECTION_LOADING_IDS). Starts visible: the panel is
    built with a lookup (the default ticker) already on its way."""
    return html.Div(id=overlay_id, className="section-loading", style={"display": "flex"},
                    children=html.Div(className="spinner"))


def _company_panel_skeleton():
    """What the Companies panel shows the instant its tab is opened, before
    build_company_panel's real content arrives: the tab's headings and its
    top sections' outlines, each with its own spinner -- rather than a
    full-page overlay hiding the whole tab. Replaced wholesale once the real
    panel lands (build_company_panel treats this as "not built yet")."""
    def card(title):
        return html.Div(
            style={"flex": "1 1 420px", "minWidth": "0", "backgroundColor": "var(--card-bg)",
                   "border": "1px solid var(--border)", "borderRadius": "14px", "padding": "0 20px 16px",
                   "minHeight": "220px", "display": "flex", "flexDirection": "column"},
            children=[html.H3(title, style={**_HEADER_STYLE, "padding": "16px 0 8px", "margin": "0"}),
                      html.Div(className="skeleton-spinner-wrap", children=html.Div(className="spinner"))],
        )
    return html.Div(
        id=_COMPANY_SKELETON_ID,
        style=_APP_CONTENT_STYLE,
        children=[
            html.H2("Stock Tracker", style=_HEADER_STYLE),
            html.Div(className="market-ticker"),
            html.Div(
                style=_OVERVIEW_CARD_STYLE,
                children=html.Div(className="market-overview-body skeleton-spinner-wrap",
                                  children=html.Div(className="spinner")),
            ),
            _movers_mode_toggle(None),
            html.Div(style={"display": "flex", "gap": "48px", "flexWrap": "wrap"},
                     children=[card("Today's Top Gainers"), card("Today's Top Losers")]),
            html.P(_MOVERS_NOTE, style={**_PARA_STYLE, "fontSize": "13px"}),
            html.Div(
                className="heatmap-card",
                style=_HEATMAP_CARD_STYLE,
                children=_heatmap_heading(html.Button("+", className="section-toggle")),
            ),
            html.Hr(style=_SECTION_DIVIDER_STYLE),
            html.H3("Look Up a Stock", style=_LOOKUP_HEADING_STYLE),
            html.Div(
                style={"backgroundColor": "var(--card-bg)", "border": "1px solid var(--border)",
                       "borderRadius": "14px", "marginTop": "24px", "minHeight": "420px",
                       "display": "flex", "flexDirection": "column"},
                children=html.Div(className="skeleton-spinner-wrap", children=html.Div(className="spinner")),
            ),
        ],
    )


_COMPANY_SKELETON_ID = "company-skeleton"


# What the Companies view opens on when nothing else was picked.
_DEFAULT_TICKER = "AAPL"


def _company_tracker_children(initial_ticker=None):
    financials_1, valuation_1 = _financials_valuation_blocks("")
    return [
        # Kept here (not inside the per-ticker blocks) because callbacks
        # that are always on the page read them -- e.g. update_price_chart
        # takes rows-store-2 as an Input even outside Compare mode -- and
        # Compare mode's own blocks are only built on demand (see
        # build_compare_panels).
        dcc.Store(id="rows-store"),
        dcc.Store(id="suppress-next-suggestions", data=False),
        dcc.Store(id="rows-store-2"),
        dcc.Store(id="suppress-next-suggestions-2", data=False),
        # {"ticker", "title"} the moment a lookup's ticker is known -- set by
        # resolve_ticker_fast/_2 from the in-memory ticker map, in parallel
        # with (not after) the SEC lookup that fills rows-store. The price
        # chart, header/KPI tiles and earnings chart key off this, since
        # none of them need SEC data to start.
        dcc.Store(id="ticker-store"),
        dcc.Store(id="ticker-store-2"),
        html.H2("Stock Tracker", id="company-main-heading", style=_HEADER_STYLE),
        _market_ticker_bar(),
        _overview_card(),
        html.Div(
            id="company-movers-wrap",
            children=[
                _movers_mode_toggle("movers-mode"),
                html.Div(
                    style={"display": "flex", "gap": "48px", "flexWrap": "wrap"},
                    children=[
                        _movers_card("Today's Top Gainers", "top-gainers-container", "top-gainers-title"),
                        _movers_card("Today's Top Losers", "top-losers-container", "top-losers-title"),
                    ],
                ),
                html.P(_MOVERS_NOTE, id="company-movers-note", style={**_PARA_STYLE, "fontSize": "13px"}),
                _heatmap_card(),
            ],
        ),
        # Full, already-sorted lists live in the *-records stores; only a
        # growing prefix gets built into rows -- see load_day_movers/
        # render_mover_rows and the movers scroll-poll callbacks below.
        # Both modes' full lists ({"price": {...}, "options": {...} or
        # None}), so switch_movers_mode can swap the cards between them
        # without another fetch; the *-records stores below hold whichever
        # mode is showing.
        dcc.Store(id="movers-all-records", data=None),
        dcc.Store(id="movers-scroll-reset"),
        dcc.Store(id="top-gainers-records", data=[]),
        dcc.Store(id="top-gainers-visible-count", data=_MOVERS_PAGE_SIZE),
        dcc.Interval(id="top-gainers-scroll-poll", interval=1200, n_intervals=0),
        dcc.Store(id="top-losers-records", data=[]),
        dcc.Store(id="top-losers-visible-count", data=_MOVERS_PAGE_SIZE),
        dcc.Interval(id="top-losers-scroll-poll", interval=1200, n_intervals=0),
        dcc.Interval(id="market-refresh", interval=_MARKET_REFRESH_MS, n_intervals=0),
        html.Hr(id="lookup-stock-divider", style=_SECTION_DIVIDER_STYLE),
        html.H3("Look Up a Stock", id="lookup-stock-heading", style=_LOOKUP_HEADING_STYLE),
        # stock-header-{meta,name,price,change} start as placeholder/blank
        # text and are filled in by update_price_chart/update_company_overview
        # once a ticker's loaded (see those callbacks) -- price/change used
        # to be baked into the Plotly chart's own title; pulling them out
        # into real HTML lets the chart itself go quiet (no title, no
        # gridlines) while still surfacing the numbers prominently.
        html.Div(
            id="stock-header",
            style={"display": "flex", "justifyContent": "space-between", "alignItems": "flex-end",
                   "gap": "16px", "flexWrap": "wrap"},
            children=[
                html.Div(
                    id="stock-header-name-block",
                    style={"display": "flex", "flexDirection": "column", "gap": "6px"},
                    children=[
                        html.Div(id="stock-header-meta", style={"fontSize": "12px", "color": "var(--body-text)",
                                                                  "fontFamily": "'IBM Plex Mono', monospace"}),
                        html.Div(id="stock-header-name",
                                 style={"fontSize": "28px", "fontWeight": "600", "letterSpacing": "-0.02em",
                                        "color": "var(--text)"}),
                    ],
                ),
                # Two-segment toggle (same pill styling as the range picker
                # below) rather than a single button whose label swaps --
                # both modes stay visible so it reads as a toggle, not an
                # action. sync_compare_mode below turns its selected value
                # into the "compare-mode" store every other callback in
                # Compare mode actually keys off.
                dcc.Tabs(
                    id="compare-mode-tabs",
                    value="single",
                    mobile_breakpoint=0,
                    style={**_NAV_CONTAINER_STYLE, "marginTop": "0"},
                    children=[
                        dcc.Tab(label="Single Stock", value="single", style=_NAV_TAB_STYLE,
                                selected_style=_NAV_TAB_SELECTED_STYLE),
                        dcc.Tab(label="+ Compare", value="compare", style=_NAV_TAB_STYLE,
                                selected_style=_NAV_TAB_SELECTED_STYLE),
                    ],
                ),
            ],
        ),
        dcc.Store(id="compare-mode", data=False),
        html.Div(
            id="ticker-search-row",
            className="lookup-search-row",
            style={"display": "flex", "gap": "12px", "alignItems": "flex-end",
                   "flexWrap": "wrap"},
            children=[
                html.Div(
                    className="ticker-search-wrap",
                    style={"position": "relative"},
                    children=[
                        html.Label("Ticker or company name"),
                        dcc.Input(id="company-input", type="text", value=initial_ticker or _DEFAULT_TICKER,
                                  placeholder="e.g. AAPL or Apple",
                                  autoComplete="off", n_submit=0,
                                  style={"width": "220px", "display": "block", "color": "var(--text)"}),
                        html.Div(id="company-suggestions", style=_SUGGESTIONS_CONTAINER_STYLE),
                    ],
                ),
                # Hidden until Compare mode is on (see render_compare_mode).
                html.Div(
                    id="compare-ticker-wrap",
                    className="ticker-search-wrap",
                    style={"position": "relative", "display": "none"},
                    children=[
                        html.Label("Compare to"),
                        dcc.Input(id="company-input-2", type="text", value="",
                                  placeholder="e.g. NVDA or Nvidia",
                                  autoComplete="off", n_submit=0,
                                  style={"width": "220px", "display": "block", "color": "var(--text)"}),
                        html.Div(id="company-suggestions-2", style=_SUGGESTIONS_CONTAINER_STYLE),
                    ],
                ),
                # One "+ Add to list" pill for the stock on screen: its menu
                # (filled by render_add_to_menu) toggles the sidebar watchlist
                # and adds to any portfolio. Opened/closed by custom.js (a
                # data-open attribute on the wrapper), not a Dash prop, so a
                # click outside or Escape can close it without a round trip.
                html.Div(id="add-to-wrap", className="add-to-wrap", children=[
                    html.Button(id="add-to-btn", n_clicks=0, type="button", className="add-to-btn",
                                **{"aria-haspopup": "menu", "aria-expanded": "false"},
                                children=_add_to_button_children(None)),
                    html.Div(id="add-to-menu", className="add-to-menu", role="menu"),
                ]),
            ],
        ),
        dcc.Loading(
            custom_spinner=html.Div(className="spinner"),
            children=html.Div(id="status-msg", className="collapse-when-empty", style={"marginTop": "16px", "whiteSpace": "pre-wrap"}),
        ),
        html.Div(id="company-candidates", className="collapse-when-empty", style={"marginTop": "8px"}),
        html.Div(
            id="compare-status-wrap",
            style={"display": "none"},
            children=[
                dcc.Loading(
                    custom_spinner=html.Div(className="spinner"),
                    children=html.Div(id="status-msg-2", className="collapse-when-empty", style={"marginTop": "8px", "whiteSpace": "pre-wrap"}),
                ),
                html.Div(id="company-candidates-2", className="collapse-when-empty", style={"marginTop": "8px"}),
            ],
        ),
        # Chart card: High/Low + range picker sit above the (now title-less,
        # gridline-less) chart itself, inside one bordered card. id'd (not
        # just styled) so the mobile media query can break it out to the
        # full viewport width instead of sitting inset like everything
        # else on the page (see #stock-chart-card in custom.css).
        # KPI tiles (1/3) and chart (2/3) side by side, so the numbers stay
        # in view next to the chart. flex-basis in the same 2:1 ratio as
        # flex-grow keeps that split exact; below ~880px of room they wrap
        # and stack, as on mobile. row-reverse: tiles on the left when side
        # by side, but the chart (first in the DOM) still comes first once
        # they stack.
        html.Div(
            id="stock-chart-kpi-row",
            style={"display": "flex", "flexDirection": "row-reverse", "flexWrap": "wrap", "gap": "16px",
                   "alignItems": "stretch",
                   "marginTop": "24px"},
            children=[
                html.Div(
                    id="stock-chart-card",
                    style={"backgroundColor": "var(--card-bg)", "border": "1px solid var(--border)",
                           "borderRadius": "14px", "padding": "18px 20px 12px",
                           "position": "relative", "flex": "2 1 580px", "minWidth": "0"},
                    children=[
                        _section_loading_overlay("price-loading"),
                        # Right above the chart itself (not up in the page header)
                        # so the number you're looking at and the chart explaining
                        # it sit together -- same on mobile and desktop, a real DOM
                        # position rather than a CSS reorder.
                        html.Div(
                            id="stock-header-price-inline",
                            style={"display": "flex", "alignItems": "baseline", "flexWrap": "wrap",
                                   "gap": "4px 12px", "marginBottom": "12px"},
                            children=[
                                html.Span(id="stock-header-price",
                                          style={"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "26px",
                                                 "color": "var(--text)"}),
                                html.Span(id="stock-header-change",
                                          style={"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "13px"}),
                                # Pre-market/after-hours price and move (1D only).
                                html.Span(id="stock-header-ext",
                                          style={"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "12px"}),
                            ],
                        ),
                        # "Nov 13, 11:29 AM UTC-5 · USD" -- when the price above is
                        # from (see _price_as_of_text).
                        html.Div(id="stock-header-asof", className="collapse-when-empty",
                                 style={"fontSize": "12px", "color": "var(--body-text)",
                                        "marginTop": "-8px", "marginBottom": "12px"}),
                        html.Div(
                            id="stock-chart-header-row",
                            style={"display": "flex", "justifyContent": "space-between", "alignItems": "center",
                                   "gap": "12px", "flexWrap": "wrap"},
                            children=[
                                html.Div(
                                    style={"display": "flex", "gap": "18px", "fontSize": "12px",
                                           "color": "var(--body-text)"},
                                    children=[
                                        html.Span(["High ", html.Span(
                                            id="stock-header-hi",
                                            style={"fontFamily": "'IBM Plex Mono', monospace", "color": "var(--text)"})]),
                                        html.Span(["Low ", html.Span(
                                            id="stock-header-lo",
                                            style={"fontFamily": "'IBM Plex Mono', monospace", "color": "var(--text)"})]),
                                    ],
                                ),
                                dcc.Tabs(
                                    id="range-tabs",
                                    value="1D",
                                    mobile_breakpoint=0,
                                    style={**_NAV_CONTAINER_STYLE, "marginTop": "0"},
                                    children=[dcc.Tab(label=k, value=k, style=_NAV_TAB_STYLE,
                                                       selected_style=_NAV_TAB_SELECTED_STYLE)
                                              for k in RANGE_KEYS],
                                ),
                            ],
                        ),
                        dcc.Interval(id="price-chart-refresh", interval=15000, n_intervals=0),
                        # The ticks of price-chart-refresh that actually reach the
                        # server -- see gate_price_chart_refresh.
                        dcc.Store(id="price-chart-tick", data=None),
                        # Drives the live-price dot's pulsing halo -- deliberately not
                        # wired to update_price_chart; a clientside callback below
                        # just tweaks the existing figure's marker opacity in place
                        # (see build_price_figure) rather than round-tripping to the
                        # server every ~1s.
                        dcc.Interval(id="price-pulse-interval", interval=900, n_intervals=0),
                        html.Div(id="price-pulse-sink", style={"display": "none"}),
                        # No dcc.Loading here (unlike elsewhere in this app): its
                        # spinner overlay would flash over the whole chart on every
                        # 15s auto-refresh, which is the "blinks when it refreshes"
                        # behavior -- the chart swap itself is fast enough not to
                        # need loading feedback.
                        html.Div(
                            dcc.Graph(
                                id="price-chart",
                                figure=empty_price_figure(),
                                config={"displayModeBar": False},
                            ),
                            style={"marginTop": "8px"},
                        ),
                    ],
                ),
                # Filled in by update_company_overview once a ticker's loaded.
                # Two columns of tiles; beside the chart, the rows stretch to its
                # height (flex column + gridAutoRows 1fr).
                html.Div(
                    id="stock-kpi-wrap",
                    style={"position": "relative", "minHeight": "80px", "flex": "1 1 290px", "minWidth": "0",
                           "display": "flex", "flexDirection": "column"},
                    children=[
                        _section_loading_overlay("kpi-loading"),
                        # Compare mode only (see render_compare_mode): in single
                        # mode the page header already names the ticker, and
                        # without it the top tiles line up with the chart card.
                        html.Div(id="stock-kpi-label", style={**_KPI_SECTION_LABEL_STYLE, "display": "none"}),
                        html.Div(id="stock-kpi-grid",
                                 style={"display": "grid", "gridTemplateColumns": "repeat(2, minmax(0, 1fr))",
                                        "gridAutoRows": "1fr", "gap": "10px", "flex": "1"}),
                    ],
                ),
            ],
        ),
        # What the company does -- see _company_description. Full width
        # under the chart/KPI row rather than squeezed into the KPI column.
        html.Div(id="stock-description"),
        # Compare mode's second ticker gets its own labeled KPI row right
        # below the first, rather than being squeezed beside it -- five
        # tiles per ticker is already a lot of horizontal room to share.
        # Hidden until Compare mode is on (see render_compare_mode), same
        # as compare-ticker-wrap/financials-col-2 above.
        html.Div(
            id="stock-kpi-wrap-2",
            style={"marginTop": "16px", "display": "none"},
            children=[
                html.Div(id="stock-kpi-label-2", style=_KPI_SECTION_LABEL_STYLE),
                html.Div(id="stock-kpi-grid-2",
                         # At most 4 per row (8 tiles -> an even 4x2), min 150px wide.
                         style={"display": "grid",
                                "gridTemplateColumns": "repeat(auto-fit, minmax(max(150px, calc((100% - 30px) / 4)), 1fr))",
                                "gap": "10px"}),
            ],
        ),
        html.Div(
            id="financials-columns",
            style={"display": "flex", "flexWrap": "wrap", "gap": "32px", "alignItems": "flex-start",
                   "marginTop": "24px"},
            children=[
                # financials_1[:2] are the News and Earnings blocks, which
                # load off the fast ticker store -- kept outside the
                # Financials spinner so they aren't hidden while the slower
                # SEC lookup finishes.
                html.Div(style={"flex": "1", "minWidth": "0"}, children=[
                    *financials_1[:2],
                    html.Div(style={"position": "relative"},
                             children=[_section_loading_overlay("financials-loading"), *financials_1[2:]]),
                ]),
                # Hidden until Compare mode is on (see render_compare_mode).
                html.Div(id="financials-col-2", style={"flex": "1", "minWidth": "0", "display": "none"},
                         children=[]),
            ],
        ),
        # Valuation panels stack (full width each) rather than sitting side
        # by side like Financials above -- two DCF assumption panels + charts
        # squeezed into half-width columns each was unreadably cramped.
        html.Div(id="valuation-col-1", children=valuation_1),
        # Hidden until Compare mode is on (see render_compare_mode).
        # financials-col-2 and valuation-col-2 start empty and are filled
        # the first time Compare mode turns on (build_compare_panels) --
        # building both full copies up front (tables, tabs, DCF inputs,
        # charts) cost seconds of main-thread time on a phone for a panel
        # most visits never open.
        html.Div(id="valuation-col-2", style={"marginTop": "40px", "display": "none"}, children=[]),
    ]


EMPTY_COLS = [{"name": "Breakdown", "id": "line"}]

# All Equity Positions loads incrementally (see the scroll-poll-interval
# clientside callbacks below) rather than sending every holding to the
# table at once, since some managers file thousands of positions. 50
# rather than 100: every sort re-renders the whole visible slice, and
# at 100 rows a sort took ~0.7s on a phone-speed CPU (~0.45s at 50).
_POSITIONS_PAGE_SIZE = 50

# Same reasoning, for the Politicians tab's Recent Trades/Leaderboard
# cards (see recent-trades-scroll-poll/congress-leaderboard-scroll-poll
# below) -- each row is a richer hand-built card (member/chamber block,
# ticker, a colored BUY/SELL pill, a log-scale range bar) than a plain
# DataTable row, so a smaller page than _POSITIONS_PAGE_SIZE keeps the
# first render snappy.
_ACTIVITY_PAGE_SIZE = 30

# Companies tab's Top Gainers/Losers cards -- same incremental-load
# mechanism as _ACTIVITY_PAGE_SIZE above, starting at a top-10.
_MOVERS_PAGE_SIZE = 10
_MOVERS_FETCH_COUNT = 100
# How often an open Companies tab reloads its market data (see load_day_movers),
# matching the S&P 500 quotes' cache so each reload can bring something new.
_MARKET_REFRESH_MS = 10 * 60 * 1000
_MOVERS_NOTE = "Today's biggest moves among US-listed stocks with a market cap of roughly $2B+. Up to 10min lag"
# The movers cards' "Rank by" toggle (movers-mode): mode -> (pill label,
# gainers card title, losers card title). "options" ranks S&P 500 stocks by
# the day-over-day % change in their call/put open-interest ratio, from the
# snapshot build_options_snapshot.py commits each weekday late morning
# (see stock_price.load_options_movers).
_MOVERS_MODES = {
    "price": ("Price", "Today's Top Gainers", "Today's Top Losers"),
    "options": ("Call/Put Ratio", "Call/Put Ratio Gainers", "Call/Put Ratio Losers"),
}
_OPTIONS_MOVERS_EMPTY_MSG = ("Call/put ratio changes show up once two trading days of options data have been "
                             "collected -- check back after the next open.")
# A move this big (in %, either way) gets a tile's full red/green; smaller
# ones fade toward the neutral midpoint. Fixed rather than scaled to the day's
# range, so a quiet day reads as quiet. Also labels the legend, whose gradient
# in custom.css uses the same three colors.
_HEATMAP_COLOR_LIMIT = 3
_HEATMAP_NEUTRAL_RGB = (58, 58, 55)
_HEATMAP_UP_RGB = (27, 125, 81)
_HEATMAP_DOWN_RGB = (194, 70, 58)
# Proportions the tiles are laid out for (custom.css's desktop .heatmap-body
# height against the content width), since they're positioned in % and stretch
# with the card. _HEATMAP_SECTOR_LABEL_HEIGHT matches .heatmap-sector-label.
_HEATMAP_LAYOUT_WIDTH = 1120
_HEATMAP_LAYOUT_HEIGHT = 440
_HEATMAP_SECTOR_LABEL_HEIGHT = 18

_FILTER_PANEL_STYLE = {
    "minWidth": "180px", "maxWidth": "180px",
    "backgroundColor": "var(--card-bg)", "borderRadius": "8px",
    "padding": "12px", "flex": "0 0 auto",
}
_FILTER_INPUT_STYLE = {"width": "100%", "fontSize": "12px", "color": "var(--text)", "boxSizing": "border-box"}

# Columns hold raw numeric values (not pre-formatted strings) so
# sort_action="native" sorts numerically instead of lexicographically —
# display formatting is applied separately via these Format specs. A
# missing ΔShares/ΔValue % (a brand-new position with no prior-quarter
# base) is stored as None and rendered via .nully("New"); Dash's native
# sort treats null as larger than any number, which conveniently puts new
# positions first when sorting that column descending, last when ascending.
_MONEY_FORMAT = Format(precision=2, scheme=Scheme.fixed, group=True)
_PORTFOLIO_PCT_FORMAT = Format(precision=4, scheme=Scheme.fixed)
_DELTA_PORTFOLIO_PCT_FORMAT = Format(precision=4, scheme=Scheme.fixed, sign=Sign.positive)
_DELTA_PCT_OR_NEW_FORMAT = Format(precision=2, scheme=Scheme.fixed, sign=Sign.positive).nully("New")
_DELTA_SHARES_VALUE_FORMAT = Format(precision=2, scheme=Scheme.fixed, sign=Sign.positive, group=True)
# share_price/prev_share_price are None for a position with no shares held
# that quarter (brand-new or fully-exited) -- "—" rather than "New" since
# there's no meaningful price to show either way.
_SHARE_PRICE_FORMAT = Format(precision=2, scheme=Scheme.fixed, group=True).nully("—")

# Ranked by delta_shares_value_m -- the change in share count priced at the
# last known per-share price -- rather than portfolio-% change: a
# position's value/weight can rise or fall purely from the stock's price
# moving with zero trading, so ranking by shares isolates actual
# buying/selling activity, but a raw share-count change means nothing
# without pricing it (10,000 shares of a $5 stock vs. a $500 one are very
# different trades). See build_holdings_comparison.


def _manager_row_to_record(r, companies):
    return {
        "issuer": r["issuer"],
        "shares_m": r["shares_m"],
        "prev_shares_m": r["prev_shares_m"],
        "delta_shares_m": r["delta_shares_m"],
        "delta_shares_value_m": r["delta_shares_value_m"],
        "value_m": r["value_m"],
        "portfolio_pct": r["portfolio_pct"],
        "delta_pct": r["delta_pct"],
        # Best-effort 13F-issuer-name -> ticker match (see
        # resolve_ticker_for_security) -- "" rather than None so the
        # DataTable's style_data_conditional filter_query below (which
        # can't test for None/falsy) has a plain string to compare
        # against. Makes the security name clickable through to the
        # Public Company Tracker when resolved (_build_delta_bar_row,
        # all-positions-table's conditional styling).
        "resolved_ticker": resolve_ticker_for_security(r["issuer"], companies) or "",
    }


def _top_buy_row_to_record(r, companies):
    return {
        "manager_name": r["manager_name"],
        "cik": int(r["cik"]),
        "total_portfolio_value_m": r["total_portfolio_value_m"],
        "issuer": r["issuer"],
        "delta_shares_value_pct_of_portfolio": r["delta_shares_value_pct_of_portfolio"],
        "delta_shares_value_m": r["delta_shares_value_m"],
        "delta_shares_pct": r["delta_shares_pct"],
        "value_m": r["value_m"],
        "portfolio_pct": r["portfolio_pct"],
        "filing_date": r.get("filing_date"),
        # See _manager_row_to_record's matching comment.
        "resolved_ticker": resolve_ticker_for_security(r["issuer"], companies) or "",
    }


# delta_shares_pct is None for a brand-new position (see
# _DELTA_PCT_OR_NEW_FORMAT elsewhere) -- the same signal used here to tag
# cards/bar-rows as New vs Added vs Trimmed, and by the position-filter
# chips' predicate below.
# The Managers page's Highlights carousel and Top Buys strip are built as
# HTML, one dcc.Markdown per list, not as Dash components: a card was ~35
# components (every span and wrapper is one), ~2,400 across both lists, and
# Dash's renderer does work for every component in the layout on every
# update anywhere in the app, hidden or not -- it made every other view
# (Portfolios above all) re-render about twice as slowly. Their links carry
# data-hl-kind / data-hl-key; custom.js turns a click on one into
# hl-link-click, which select_global_search_result (a ticker) and
# select_manager_candidate (a fund) act on.
def _esc(v):
    return html_lib.escape(str(v), quote=True)


def _css(style):
    return ";".join(f"{re.sub(r'([A-Z])', lambda m: '-' + m.group(1).lower(), k)}:{v}" for k, v in style.items())


_VOID_TAGS = {"img", "br", "hr"}


def _h(tag, text="", inner=None, cls=None, style=None, **attrs):
    """An HTML element as a string. `text` / `inner` (strings, joined) must
    already be escaped; attribute values are escaped here. Void elements
    are self-closed -- dcc.Markdown silently renders nothing at all for a
    block with an unclosed <img>."""
    parts = [tag]
    if cls:
        parts.append(f'class="{_esc(cls)}"')
    if style:
        parts.append(f'style="{_esc(_css(style))}"')
    parts += [f'{k}="{_esc(v)}"' for k, v in attrs.items() if v is not None]
    if tag in _VOID_TAGS:
        return f"<{' '.join(parts)}/>"
    body = text + "".join(inner or [])
    return f"<{' '.join(parts)}>{body}</{tag}>"


def _cards_block(cards):
    """Card HTML strings as one component. display: contents, so the cards
    lay out as the parent's own children (the carousel track, the Top Buys
    strip). Joined with no newline: a blank line would end the HTML block
    and the rest would be read as Markdown."""
    return dcc.Markdown("".join(cards), dangerously_allow_html=True, style={"display": "contents"},
                        className="cards-block")


def _delta_tag(delta_shares_pct):
    if delta_shares_pct is None:
        return "New"
    if delta_shares_pct > 0:
        return "Added"
    if delta_shares_pct < 0:
        return "Trimmed"
    return "Unchanged"


_CARD_STYLE = {
    "backgroundColor": "var(--card-bg)", "border": "1px solid var(--border)", "borderRadius": "10px",
    "padding": "14px", "display": "flex", "flexDirection": "column", "gap": "10px",
    "width": "210px", "flexShrink": "0",
}
_CARD_BADGE_STYLE = {
    "fontFamily": "'IBM Plex Mono', monospace", "fontSize": "12px", "padding": "2px 7px",
    "borderRadius": "4px", "backgroundColor": "rgba(76,195,138,0.14)", "color": "var(--up)",
}


def _build_top_buy_card(r, show_filed=False):
    """One Top Buys card as HTML (see _cards_block for why not components).
    The issuer opens the Public Company Tracker and the manager's name loads
    them in Look Up a Manager below -- clicks go through data-hl-kind /
    data-hl-key (custom.js -> hl-link-click)."""
    pct = r.get("delta_shares_value_pct_of_portfolio")
    pct_text = f"+{pct:.1f}%" if pct is not None else "—"
    value_m = r.get("delta_shares_value_m") or 0
    issuer_style = {"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "15px",
                    "fontWeight": "500", "color": "var(--security-text)"}
    ticker = r.get("resolved_ticker")
    issuer = (_h("span", _esc(r["issuer"]), style={**issuer_style, "textDecoration": "underline",
                                                    "cursor": "pointer"},
                 **{"data-hl-kind": "company", "data-hl-key": ticker})
              if ticker else _h("span", _esc(r["issuer"]), style=issuer_style))
    small = {"fontSize": "11px", "color": "var(--body-text)", "fontFamily": "'IBM Plex Mono', monospace"}
    return _h("div", style=_CARD_STYLE, inner=[
        _h("div", style={"display": "flex", "justifyContent": "space-between", "alignItems": "center"},
           inner=[issuer, _h("span", _esc(pct_text), style=_CARD_BADGE_STYLE)]),
        _h("div", style={"display": "flex", "flexDirection": "column", "gap": "2px"}, inner=[
            _h("span", _esc(r["manager_name"]),
               style={"fontSize": "13px", "color": "var(--body-text)", "lineHeight": "1.35",
                      "textDecoration": "underline", "cursor": "pointer"},
               **{"data-hl-kind": "manager", "data-hl-key": r["cik"]}),
            # The manager's total public-equity AUM -- what the "Fund Size"
            # sort orders by, so it's visible why the cards land in order.
            _h("div", _esc(f"Equity AUM {_fmt_big_dollars(r['total_portfolio_value_m'] * 1e6)}"), style=small),
            # What the "Newest" sort orders by.
            _h("div", _esc(f"Filed {_quarter_end_label(r['filing_date'])}"), style=small)
            if show_filed and r.get("filing_date") else "",
        ]),
        _h("div", style={"display": "flex", "justifyContent": "space-between", "fontSize": "12px",
                         "color": "var(--body-text)", "fontFamily": "'IBM Plex Mono', monospace"},
           inner=[_h("span", _esc(f"${value_m:,.0f}M")), _h("span", _esc(_delta_tag(r.get("delta_shares_pct"))))]),
    ])


def _top_buys_strip(records, show_filed=False):
    return _cards_block([_build_top_buy_card(r, show_filed=show_filed) for r in records or []])


def _quarter_end_label(iso):
    """"2026-06-30" -> "Jun 30, 2026" for the returns table's note."""
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or "?"
    return f"{d:%b} {d.day}, {d.year}"


def _best_returns_note(rows):
    if not rows:
        return "Estimated returns will appear after the next weekly refresh of the top managers' data."
    return (f"Estimated return from {_quarter_end_label(rows[0].get('previous_period'))} to "
            f"{_quarter_end_label(rows[0].get('latest_period'))} on each manager's 13F portfolio as of the start "
            "of the quarter, as if held unchanged and ignoring trading during quarter. $1B+ equity "
            "portfolios with 10+ positions only.")


_BEST_RETURNS_PAGE_SIZE = 10


def _render_best_return_rows(visible_count, records):
    if not records:
        return html.P("No data yet.", style={"color": "var(--body-text)", "fontSize": "13px"})
    return [_build_best_return_row(r, i + 1) for i, r in enumerate(records[:visible_count])]


def _build_best_return_row(r, rank):
    ret = r["est_return_pct"]
    up = ret >= 0
    details = f"Equity AUM {_fmt_big_dollars(r['equity_aum_m'] * 1e6)}"
    return html.Div(
        style={"display": "grid", "gridTemplateColumns": "22px minmax(0,1fr) 78px", "gap": "12px",
               "alignItems": "center", "padding": "9px 0", "borderBottom": "1px solid var(--border)",
               "fontSize": "13px"},
        children=[
            html.Span(str(rank), style={"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "12px",
                                          "color": "var(--body-text)"}),
            # Name and AUM/positions on one line; flexWrap lets the details
            # drop under the name only when the row is too narrow (phones)
            # rather than squeezing the name down to nothing.
            html.Div(
                style={"display": "flex", "flexWrap": "wrap", "alignItems": "baseline", "columnGap": "12px",
                       "rowGap": "2px", "minWidth": "0"},
                children=[
                    # Same pattern as a Top Buys card's manager name, so
                    # select_manager_candidate loads it in Look Up a Manager.
                    html.Span(r["manager_name"],
                              id={"type": "top-buy-manager-link", "cik": r["cik"], "idx": f"ret-{rank}"},
                              n_clicks=0,
                              style={"color": "var(--text)", "fontWeight": "500", "textDecoration": "underline",
                                     "cursor": "pointer", "maxWidth": "100%",
                                     "whiteSpace": "nowrap", "overflow": "hidden", "textOverflow": "ellipsis"}),
                    html.Span(details, style={"fontSize": "12px", "color": "var(--body-text)",
                                              "whiteSpace": "nowrap"}),
                ],
            ),
            html.Span(
                f"{ret:+.1f}%",
                style={"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "12px", "fontWeight": "600",
                       "textAlign": "center", "padding": "3px 0", "borderRadius": "4px",
                       "backgroundColor": "rgba(76,195,138,0.14)" if up else "rgba(229,103,90,0.14)",
                       "color": "var(--up)" if up else "var(--down)"},
            ),
        ],
    )


# Headlines carousel (Managers tab, beside Best Performing Funds): one card
# per top-100 fund whose biggest buy and/or sell this quarter was >= 1% of
# its equity AUM -- see thirteenf.headline_moves. The photo and logo come
# from data/manager_profiles.json (build_manager_profiles.py: Wikidata/
# Wikimedia Commons images committed under assets/managers/). Scrolling,
# arrows, progress bar and the 5-second auto-rotate are plain JS in
# assets/custom.js (the .hl-* handlers), so moving between cards never
# round-trips to the server.
_MANAGER_PROFILES_PATH = Path(__file__).parent / "data" / "manager_profiles.json"
_manager_profiles_cache = None


def _manager_profiles():
    global _manager_profiles_cache
    if _manager_profiles_cache is None:
        try:
            _manager_profiles_cache = json.loads(_MANAGER_PROFILES_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _manager_profiles_cache = {}
    return _manager_profiles_cache


# Notable funds ranked below this leave the "#N by AUM" rank off their card
# (thirteenf.HEADLINE_FUNDS_N's size cut, before brokers are excluded).
_HEADLINE_RANKED_FUNDS = 100
_HEADLINES_NOTE = ("The biggest buy and sell this past quarter at notable funds, when the move was at least 1% "
                   "of the fund's equity AUM. Excludes brokers, market makers, ETFs and options.")


def _quarter_label(iso):
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return ""
    return f"Q{(d.month - 1) // 3 + 1} {d.year}"


def _monogram(name):
    words = [w for w in re.split(r"[^A-Za-z0-9]+", name) if w]
    return "".join(w[0] for w in words[:2]).upper() or "?"


def _headline_avatar(profile, display_name, cik):
    person = profile.get("person") or {}
    if person.get("photo"):
        face = _h("img", src=person["photo"], alt=person.get("name", ""), cls="hl-photo")
    elif profile.get("logo"):
        # No photo on record -- the logo itself fills the circle instead.
        face = _h("div", _h("img", src=profile["logo"], alt="", cls="hl-logo-fill"), cls="hl-photo")
    else:
        # Same hue for the same fund every time.
        face = _h("div", _esc(_monogram(display_name)), cls="hl-photo hl-monogram",
                  style={"backgroundColor": f"hsl({int(cik) * 47 % 360}, 45%, 38%)"})
    badge = (_h("div", _h("img", src=profile["logo"], alt=""), cls="hl-badge")
             if profile.get("logo") and person.get("photo") else "")
    return _h("div", face + badge, cls="hl-avatar")


def _headline_move_block(move, buy, companies):
    issuer = " ".join(move["issuer"].split())  # some filers pad names: "SPACE   EXPLORATION"
    bare_issuer = SHARE_CLASS_SUFFIX_RE.sub("", issuer).strip() or issuer
    ticker = (resolve_ticker_for_security(issuer, companies)
              or resolve_ticker_for_security(bare_issuer, companies))
    # A tap on the ticker jumps to the Public Company Tracker, like the Top
    # Buys cards. No ticker (a private or foreign listing): just the
    # company name, not styled like a link.
    target = (_h("span", _esc(ticker), cls="hl-ticker hl-link", title=issuer,
                 **{"data-hl-kind": "company", "data-hl-key": ticker})
              if ticker else _h("span", _esc(bare_issuer.title()), cls="hl-issuer", title=issuer))
    return _h("div", cls=f"hl-move {'hl-buy' if buy else 'hl-sell'}", inner=[
        _h("div", cls="hl-move-top", inner=[
            _h("span", "▲ Bought" if buy else "▼ Sold", cls="hl-move-label"),
            _h("span", _esc(f"{move['pct_of_aum']:.1f}% of AUM"), cls="hl-move-pct")]),
        _h("div", cls="hl-move-main", inner=[
            _h("span", _esc(_fmt_big_dollars(move["value_m"] * 1e6)), cls="hl-move-amount"), target]),
        _h("div", _esc(f"{bare_issuer.title() + ' · ' if ticker else ''}{move['change']}"), cls="hl-move-sub"),
        _h("div", _esc(_headline_position_text(move)), cls="hl-move-sub hl-move-position"),
    ])


def _headline_position_text(move):
    if not move.get("position_value_m"):
        return "Position fully sold" if move.get("change") == "Exited" else ""
    return (f"Position now {_fmt_big_dollars(move['position_value_m'] * 1e6)} · "
            f"{move['position_pct']:.1f}% of portfolio")


def _build_headline_card(h, i, total, companies):
    cik = str(h["cik"])
    profile = _manager_profiles().get(cik) or {}
    display_name = profile.get("display_name") or h["manager_name"]
    person = profile.get("person") or {}
    who = " · ".join(p for p in (person.get("name"), person.get("title")) if p)
    # A famous fund far down the size ranking (Scion, Pershing Square) is
    # here because it's on thirteenf.NOTABLE_FUND_CIKS, not for its rank,
    # so "#290 by AUM" would only read oddly -- leave the rank off.
    notable = h.get("notable") and h["aum_rank"] > _HEADLINE_RANKED_FUNDS
    meta = " · ".join(p for p in (None if notable else f"#{h['aum_rank']} by AUM",
                                  f"{_fmt_big_dollars(h['equity_aum_m'] * 1e6)} equity",
                                  _quarter_label(h["latest_period"])) if p)
    moves = [_headline_move_block(h["buy"], True, companies)] if h.get("buy") else []
    if h.get("sell"):
        moves.append(_headline_move_block(h["sell"], False, companies))
    credit = ""
    if person.get("photo"):
        credit_text = "Photo: " + ", ".join(p for p in (person.get("credit") or "Wikimedia Commons",
                                                       person.get("license")) if p)
        credit = _h("span", _esc(credit_text), cls="hl-credit", title=f"{credit_text} (via Wikimedia Commons)")
    return _h("div", cls="hl-card", **{"aria-roledescription": "slide",
                                       "aria-label": f"{i + 1} of {total}: {display_name}"}, inner=[
        _h("div", cls="hl-head", inner=[
            _headline_avatar(profile, display_name, cik),
            _h("div", cls="hl-id", inner=[
                # Loads this fund in Look Up a Manager below (see
                # select_manager_candidate).
                _h("span", _esc(display_name), cls="hl-fund hl-link", title=h["manager_name"],
                   **{"data-hl-kind": "manager", "data-hl-key": cik}),
                _h("div", _esc(who), cls="hl-person") if who else "",
                _h("div", _esc(meta), cls="hl-meta"),
            ]),
        ]),
        _h("div", "".join(moves), cls="hl-moves"),
        _h("div", cls="hl-foot", inner=[
            _h("span", _esc(f"Filed {_quarter_end_label(h['filing_date'])}" if h.get("filing_date") else "")),
            credit,
        ]),
    ])


# The carousel leads with the best-known funds -- the top this many by
# profile popularity (12 months' Wikipedia views, see
# build_manager_profiles._add_popularity) -- then the rest largest first.
_HEADLINE_POPULAR_FIRST = 20


def _order_headlines(headlines):
    profiles = _manager_profiles()

    def popularity(h):
        return (profiles.get(str(h["cik"])) or {}).get("popularity") or 0

    popular = sorted((h for h in headlines if popularity(h)), key=popularity, reverse=True)
    popular = popular[:_HEADLINE_POPULAR_FIRST]
    lead = {id(h) for h in popular}
    rest = sorted((h for h in headlines if id(h) not in lead),
                  key=lambda h: h.get("equity_aum_m") or 0, reverse=True)
    return popular + rest


def _build_headlines_carousel(headlines, companies):
    if not headlines:
        return html.P("No headline moves this quarter.", style={"color": "var(--body-text)", "fontSize": "13px"})
    headlines = _order_headlines(headlines)
    total = len(headlines)
    return html.Div(
        className="hl-carousel",
        **{"aria-roledescription": "carousel", "aria-label": "Fund highlights"},
        children=[
            html.Div(_cards_block([_build_headline_card(h, i, total, companies)
                                   for i, h in enumerate(headlines)]),
                     className="hl-track", tabIndex="0"),
            html.Div(
                className="hl-controls",
                children=[
                    html.Button("‹", className="hl-nav hl-prev", title="Previous fund", **{"aria-label": "Previous fund"}),
                    # Position readout + a progress bar you can click to
                    # jump (dots stopped fitting past ~30 cards). custom.js
                    # keeps both in step with the track's scroll.
                    html.Div(
                        className="hl-progress-wrap",
                        children=[
                            html.Span(f"1 / {total}", className="hl-pos"),
                            html.Div(html.Div(className="hl-progress-fill",
                                              style={"width": f"{100 / total:.3f}%"}),
                                     className="hl-progress", title="Jump to a card",
                                     **{"data-total": str(total)}),
                        ],
                    ),
                    html.Button("›", className="hl-nav hl-next", title="Next fund", **{"aria-label": "Next fund"}),
                ],
            ),
        ],
    )


# Large Moves by Stock Ticker (under the Top Buys cards): stocks
# several hand-picked funds bought, sold, opened or dropped in the same
# quarter -- see smart_money.py. HTML like the cards above (see _cards_block);
# a row opens to its funds with <details>, so it needs no callback.
def _smart_money_name(row, companies):
    ticker, name, issuer = resolve_row(row, companies)
    link = (_h("span", _esc(ticker), cls="sm-ticker hl-link", title=issuer,
               **{"data-hl-kind": "company", "data-hl-key": ticker}) if ticker else "")
    return _h("span", cls="sm-name", inner=[link, _h("span", _esc(name), cls="sm-company", title=issuer)])


def _smart_money_fund_link(move):
    return _h("span", _esc(move["fund"]), cls="hl-link sm-fund",
              **{"data-hl-kind": "manager", "data-hl-key": move["cik"]})


def _smart_money_is_buy(move):
    return move["kind"] in ("new", "added")


def _smart_money_action(move):
    """"Added 64%", "New position", "Sold out", ... for one fund's move."""
    kind, change = move["kind"], move["change_pct"]
    if kind == "new":
        return "New position"
    if kind == "exited":
        return "Sold out"
    if kind == "added":
        if move["prev_weight"] < 0.1:
            return "Built up from under 0.1%"
        return f"Added {change:.0f}%" if change < 400 else f"Grew to {change / 100 + 1:.0f}x the shares"
    return f"Cut {abs(change):.0f}%" if change > -99 else "Sold over 99%"


def _build_smart_money_row(row, buying, companies):
    buys = [m for m in row["moves"] if _smart_money_is_buy(m)]
    sells = [m for m in row["moves"] if not _smart_money_is_buy(m)]
    sides = [("buy", buys, "bought"), ("sell", sells, "sold")]
    if not buying:
        sides.reverse()
    blocks = [_h("span", cls=f"sm-block sm-{side}", title=f"{m['fund']}: {_smart_money_action(m)}")
              for side, moves, _verb in sides for m in moves]
    counts = " · ".join(f"{len(moves)} {verb}" for _side, moves, verb in sides if moves)
    funds = [_h("div", cls="sm-fund-row", inner=[
        _smart_money_fund_link(m),
        _h("span", _esc(_smart_money_action(m)), cls=f"sm-text-{side}"),
        _h("span", _esc(f"{m['prev_weight']:.1f}% → {m['weight']:.1f}%"), cls="sm-weight",
           title="Share of the fund's portfolio, previous quarter to latest"),
    ]) for side, moves, _verb in sides for m in moves]
    return _h("details", cls="sm-row", inner=[
        _h("summary", cls="sm-summary", inner=[
            _smart_money_name(row, companies),
            _h("span", "".join(blocks), cls="sm-blocks", **{"aria-hidden": "true"}),
            _h("span", _esc(counts), cls="sm-counts"),
        ]),
        _h("div", "".join(funds), cls="sm-funds"),
    ])


def _build_smart_money_short_row(row, companies):
    """An opened/dropped stock with its funds alongside, and the share of
    each fund's portfolio it is now (opened) or was before (dropped)."""
    funds = [_h("span", cls="sm-chip", inner=[
        _smart_money_fund_link(m),
        _h("span", _esc(f"{m['weight'] if _smart_money_is_buy(m) else m['prev_weight']:.1f}%"), cls="sm-weight"),
    ]) for m in row["moves"]]
    return _h("div", cls="sm-short-row", inner=[_smart_money_name(row, companies),
                                                _h("span", "".join(funds), cls="sm-chips")])


def _smart_money_card(title, note, rows):
    body = _cards_block(rows) if rows else html.P("None this quarter.", className="sm-empty")
    return html.Div(className="sm-card", children=[html.H4(title, className="sm-title"),
                                                   html.P(note, className="sm-note"), body])


def _smart_money_section(data, companies):
    """The whole section, or [] when the data file doesn't have it yet."""
    if not data or not data.get("fund_count"):
        return []
    return [
        html.H3("Large Moves by Stock Ticker", style={**_HEADER_STYLE, "marginTop": "56px"}),
        html.P(f"Moves shared by {data['fund_count']} funds known for picking stocks, from "
               f"{_quarter_end_label(data['previous_period'])} to {_quarter_end_label(data['period'])}. Index funds, "
               "banks, market makers and quant funds are left out.",
               style={**_PARA_STYLE, "fontSize": "13px", "margin": "0 0 12px"}),
        html.Div(className="sm-grid", children=[
            _smart_money_card("Bought by the Most Funds", "Each block is a fund. Click a row to see which.",
                              [_build_smart_money_row(r, True, companies) for r in data["bought"]]),
            _smart_money_card("Sold by the Most Funds", "Each block is a fund. Click a row to see which.",
                              [_build_smart_money_row(r, False, companies) for r in data["sold"]]),
            _smart_money_card("New Positions in Common",
                              "Opened by two or more funds. The % is its share of each portfolio now.",
                              [_build_smart_money_short_row(r, companies) for r in data["opened"]]),
            _smart_money_card("Dropped in Common",
                              "Two or more funds sold at least 90%. The % is its share of each portfolio before.",
                              [_build_smart_money_short_row(r, companies) for r in data["dropped"]]),
        ]),
        html.P("Counts positions of at least 1% of a fund's portfolio where its share count changed by 10% or more. "
               "Ranked by funds buying minus funds selling, or the reverse. 13Fs come out up to 45 days after the "
               "quarter ends and don't show short positions, so funds may have traded since.",
               style={**_PARA_STYLE, "fontSize": "13px", "margin": "12px 0 0"}),
    ]


def _build_delta_bar_row(r, max_abs_value, up):
    value_m = r.get("delta_shares_value_m") or 0
    width_pct = min(100.0, abs(value_m) / max_abs_value * 100) if max_abs_value else 0.0
    color = "var(--up)" if up else "var(--down)"
    sign = "+" if value_m >= 0 else "-"
    issuer_style = {"color": "var(--security-text)", "overflow": "hidden",
                    "textOverflow": "ellipsis", "whiteSpace": "nowrap"}
    ticker = r.get("resolved_ticker")
    # Clickable through to the Public Company Tracker only when
    # resolve_ticker_for_security found one -- most bond/preferred/
    # foreign-ADR holdings won't, and stay plain text rather than a
    # dead-looking link (see that function's docstring for why).
    issuer_span = (
        html.Span(r["issuer"], id={"type": "manager-holding-link", "ticker": ticker}, n_clicks=0,
                   style={**issuer_style, "textDecoration": "underline", "cursor": "pointer"})
        if ticker else html.Span(r["issuer"], style=issuer_style)
    )
    return html.Div(
        # 151px (72 * 1.5, then * 1.4 again): security names still got cut
        # off too early. The bar column is minmax(0,1fr) -- flexible -- so
        # widening this fixed column shrinks the bar to compensate; row
        # height, the delta-value column, and gaps are all unchanged.
        style={"display": "grid", "gridTemplateColumns": "151px minmax(0,1fr) 90px", "gap": "12px",
               "alignItems": "center", "fontSize": "13px", "padding": "4px 0"},
        children=[
            issuer_span,
            html.Div(
                style={"height": "6px", "backgroundColor": "var(--card-bg-2)", "borderRadius": "3px"},
                children=html.Div(style={"height": "6px", "borderRadius": "3px",
                                          "backgroundColor": color, "width": f"{width_pct}%"}),
            ),
            html.Span(f"{sign}${abs(value_m):,.0f}M", style={"fontFamily": "'IBM Plex Mono', monospace",
                                                                "textAlign": "right", "color": color}),
        ],
    )


def _build_delta_bar_list(records, up):
    if not records:
        return [html.Div("No data.", style={"fontSize": "13px", "color": "var(--body-text)"})]
    max_abs = max((abs(r.get("delta_shares_value_m") or 0) for r in records), default=0) or 1
    return [_build_delta_bar_row(r, max_abs, up) for r in records]


def _manager_return_tile(comparison):
    """Est. return over the quarter on screen -- the same figure the Best
    Performing Funds card ranks by (thirteenf.manager_estimated_return_pct).
    "—" for past quarters, or when too little of the portfolio is priced."""
    period, previous = comparison.get("latest_period"), comparison.get("previous_period")
    try:
        label = f"Est. Q{(date.fromisoformat(period).month - 1) // 3 + 1} Return"
    except (TypeError, ValueError):
        label = "Est. Return"
    ret = manager_estimated_return_pct(comparison)
    if ret is None:
        return _manager_stat(label, None, "not available",
                             title="Not available: only the latest quarter is estimated, and only when "
                                   "at least 90% of the portfolio can be priced.")
    return _manager_stat(label, f"{ret:+.1f}%", "if held unchanged",
                         title=f"Estimated return from {_quarter_end_label(previous)} to {_quarter_end_label(period)} "
                               "on the 13F portfolio as of the start of the quarter, as if held unchanged and "
                               "ignoring trading during the quarter.")


def _manager_stat(label, value, sub="", title=None):
    """One of the figures in the manager card's header."""
    stat = html.Div([
        html.Div(label, style={**_KPI_TILE_LABEL_STYLE, "fontSize": "10px", "whiteSpace": "nowrap"}),
        html.Div(value if value is not None else "—",
                 style={"fontFamily": _MONO, "fontSize": "19px", "lineHeight": "1.3", "color": "var(--text)",
                        "whiteSpace": "nowrap", "marginTop": "4px"}),
        html.Div(sub, style={"fontSize": "12px", "color": "var(--body-text)", "marginTop": "4px"}),
    ])
    if title:
        stat.title = title
    return stat


def _manager_total_m(positions):
    """The quarter's whole portfolio value ($M), from its heaviest position's
    value and weight -- a sum would miss everything past the cap on a huge
    fund's list (see thirteenf._MAX_SNAPSHOT_POSITIONS)."""
    top = max(positions, key=lambda r: r.get("portfolio_pct") or 0)
    return top["value_m"] / (top["portfolio_pct"] / 100) if top.get("value_m") and top.get("portfolio_pct") else None


def _manager_new_exited_stat(all_positions, comparison):
    new = sum(1 for r in all_positions if r.get("shares_m") and not r.get("prev_shares_m"))
    if comparison.get("positions_truncated"):
        # Only the heaviest positions are listed, so every exit (weight 0)
        # and the smaller new ones are missing.
        return _manager_stat("New / Exited", f"{new}+ / —", "positions",
                             title="Only this fund's largest positions are loaded: new positions are a minimum, "
                                   "and exits aren't counted.")
    exited = sum(1 for r in all_positions if r.get("prev_shares_m") and not r.get("shares_m"))
    return _manager_stat("New / Exited", f"{new} / {exited}", "positions")


def _manager_summary_tiles(all_positions, comparison):
    if not all_positions:
        return []
    total_m = _manager_total_m(all_positions)
    # all_positions is already sorted by portfolio_pct descending (see
    # thirteenf.build_holdings_comparison), so the first 5 are the top 5.
    top5_weight = sum(r.get("portfolio_pct") or 0 for r in all_positions[:5])
    listed_m = sum(r.get("value_m") or 0 for r in all_positions)
    turnover = (sum(abs(r.get("delta_shares_value_m") or 0) for r in all_positions) / listed_m * 100
                if listed_m else None)
    return [
        _manager_stat("Equity AUM", _fmt_big_dollars(total_m * 1e6) if total_m else None),
        _manager_stat("Top 5 Weight", f"{top5_weight:.1f}%",
                      "concentrated" if top5_weight >= 50 else "moderate" if top5_weight >= 25 else "diversified"),
        _manager_new_exited_stat(all_positions, comparison),
        _manager_stat("Turnover", f"{turnover:.1f}%" if turnover is not None else None,
                      "" if turnover is None else "low" if turnover < 10 else "moderate" if turnover < 30 else "high"),
        _manager_return_tile(comparison),
    ]


ALL_POSITIONS_COLUMNS = [
    {"name": "Security", "id": "issuer"},
    {"name": "Shares (MM)", "id": "shares_m", "type": "numeric", "format": _MONEY_FORMAT},
    {"name": "Prev Shares (MM)", "id": "prev_shares_m", "type": "numeric", "format": _MONEY_FORMAT},
    {"name": "ΔShares %", "id": "delta_shares_pct", "type": "numeric", "format": _DELTA_PCT_OR_NEW_FORMAT},
    {"name": "~ΔShares Value ($MM)", "id": "delta_shares_value_m", "type": "numeric",
     "format": _DELTA_SHARES_VALUE_FORMAT},
    {"name": "Avg Share Price ($)", "id": "share_price", "type": "numeric", "format": _SHARE_PRICE_FORMAT},
    {"name": "Avg Prev Share Price ($)", "id": "prev_share_price", "type": "numeric",
     "format": _SHARE_PRICE_FORMAT},
    {"name": "Value ($MM)", "id": "value_m", "type": "numeric", "format": _MONEY_FORMAT},
    {"name": "Prev Value ($MM)", "id": "prev_value_m", "type": "numeric", "format": _MONEY_FORMAT},
    {"name": "ΔValue %", "id": "delta_value_pct", "type": "numeric", "format": _DELTA_PCT_OR_NEW_FORMAT},
    {"name": "Portfolio %", "id": "portfolio_pct", "type": "numeric", "format": _PORTFOLIO_PCT_FORMAT},
    {"name": "Prev Portfolio %", "id": "prev_portfolio_pct", "type": "numeric", "format": _PORTFOLIO_PCT_FORMAT},
    {"name": "ΔPortfolio %", "id": "delta_pct", "type": "numeric", "format": _DELTA_PORTFOLIO_PCT_FORMAT},
]
# Investment Manager Tracker tables get their own dark-card theme (distinct
# from the light-card Public Company Tracker tables above): dark grey
# background, white text for numeric columns, theme blue for the Security
# column.
_MANAGER_TABLE_BG = "var(--card-bg)"
_MANAGER_TABLE_CELL_STYLE = {
    **_TABLE_CELL_STYLE,
    "backgroundColor": _MANAGER_TABLE_BG,
    "color": "var(--text)",
    "border": "none",
    "borderBottom": "1px solid var(--border)",
}
_MANAGER_TABLE_HEADER_STYLE = {
    "backgroundColor": _MANAGER_TABLE_BG,
    "color": "var(--body-text)",
    "fontWeight": "500",
    "fontSize": "11px",
    "textTransform": "uppercase",
    "letterSpacing": "0.05em",
    "border": "none",
    "borderBottom": "1px solid var(--border)",
    # Column names like "Prev Portfolio %" don't fit the numeric columns'
    # natural width — wrap onto a second line instead of truncating.
    "whiteSpace": "normal",
    "height": "auto",
    "lineHeight": "1.3",
}
# Explicit per-column min widths so headers have room to wrap cleanly and,
# with style_table's overflowX "auto" below, so the All Equity Positions
# table (10 columns) scrolls horizontally instead of squeezing every
# column down to fit the container.
_MANAGER_COLUMN_WIDTHS = {
    "issuer": "200px",
    "shares_m": "95px",
    "prev_shares_m": "100px",
    "delta_shares_pct": "90px",
    "delta_shares_m": "100px",
    "delta_shares_value_m": "130px",
    "share_price": "100px",
    "prev_share_price": "115px",
    "value_m": "100px",
    "prev_value_m": "105px",
    "delta_value_pct": "90px",
    "portfolio_pct": "95px",
    "prev_portfolio_pct": "105px",
    "delta_pct": "100px",
}
_DELTA_COLUMNS = ["delta_shares_m", "delta_shares_value_m", "delta_shares_pct",
                  "delta_value_pct", "delta_pct", "delta_shares_value_pct_of_portfolio"]
_DELTA_CONDITIONALS = [
    rule for c in _DELTA_COLUMNS for rule in (
        {"if": {"filter_query": f"{{{c}}} > 0", "column_id": c}, "color": "var(--up)"},
        {"if": {"filter_query": f"{{{c}}} < 0", "column_id": c}, "color": "var(--down)"},
    )
] + [
    # null ΔShares/ΔValue % renders as "New" (see _DELTA_PCT_OR_NEW_FORMAT)
    {"if": {"filter_query": f"{{{c}}} is blank", "column_id": c}, "color": "var(--up)"}
    for c in ("delta_shares_pct", "delta_value_pct")
]
_POL_CONDITIONALS = [
    {"if": {"filter_query": '{transaction_type} = "Purchase"', "column_id": "transaction_type"},
     "color": "var(--up)", "fontWeight": "600"},
    {"if": {"filter_query": '{transaction_type} contains "Sale"', "column_id": "transaction_type"},
     "color": "var(--down)", "fontWeight": "600"},
    {"if": {"filter_query": "{net_estimated_value} < 0", "column_id": "net_estimated_value"},
     "color": "var(--down)"},
]
_MANAGER_TABLE_STYLE = dict(
    style_table={"overflowX": "auto", "backgroundColor": _MANAGER_TABLE_BG},
    style_cell=_MANAGER_TABLE_CELL_STYLE,
    style_cell_conditional=[
        {"if": {"column_id": "issuer"}, "textAlign": "left", "color": _SECURITY_TEXT_COLOR},
    ] + [
        {"if": {"column_id": col_id}, "minWidth": width, "width": width}
        for col_id, width in _MANAGER_COLUMN_WIDTHS.items()
    ],
    style_header=_MANAGER_TABLE_HEADER_STYLE,
    style_data={"backgroundColor": _MANAGER_TABLE_BG},
    style_data_conditional=_DELTA_CONDITIONALS,
)
# Public Company Tracker's Financials tables (Growth Rates, Income Statement,
# Balance Sheet, Cash Flow Statement, Top Holdings) reuse the Investment
# Manager Tracker's dark-card theme so the two tabs look consistent. A
# fixed height (rather than sizing to content) keeps every tab -- and, in
# Compare mode, both the primary and compare panel's tables -- the same
# height regardless of row count (Income Statement typically has the most
# rows, ETF Top Holdings varies with fund size); anything taller scrolls.
_FINANCIALS_TABLE_STYLE = dict(
    style_table={"overflowX": "auto", "backgroundColor": _MANAGER_TABLE_BG,
                 "height": "450px", "overflowY": "auto"},
    style_cell=_MANAGER_TABLE_CELL_STYLE,
    style_header=_MANAGER_TABLE_HEADER_STYLE,
    style_data={"backgroundColor": _MANAGER_TABLE_BG},
    # Keeps the column headers (dates/labels) visible while the body
    # scrolls, instead of scrolling them out of view along with the rows.
    fixed_rows={"headers": True},
)
_MANAGER_NOTE = ("Ranked by ΔShares Value: the change in share count priced at the last known "
                  "per-share price")
# Pooled from every precomputed top-AUM manager's own all_positions (see
# thirteenf.top_buys_across_managers) rather than a live search across
# all of them -- so this is only as current as the weekly snapshot, and
# only covers the managers that snapshot successfully precomputed.
_TOP_BUYS_NOTE = ("The biggest buys this past quarter, ranked by purchase activity as percentage of "
                   "AUM signaling largest conviction")
_TOP_BUYS_NOTE_BY_AUM = "The largest buy this past quarter from each of the 50 largest managers, ranked by fund AUM"
# Sort By options for the Top Buys cards -- value -> (label, note text,
# which load_top_buys() list it shows). Two separately precomputed lists,
# not one list re-sorted: see thirteenf.top_buys_across_managers/
# largest_managers_top_buys.
_TOP_BUYS_NOTE_NEWEST = ("The largest buy from each manager's latest 13F, most recently filed first")
_TOP_BUYS_SORTS = {
    "conviction": ("Highest Conviction", _TOP_BUYS_NOTE, "conviction"),
    "aum": ("Fund Size", _TOP_BUYS_NOTE_BY_AUM, "fund_size"),
    "newest": ("Newest", _TOP_BUYS_NOTE_NEWEST, "newest"),
}

# Politician Tracker: House and Senate members' STOCK Act disclosures
# (Periodic Transaction Reports). These report individual buy/sell events in a
# dollar RANGE rather than an exact share count, and there's no quarterly
# holdings snapshot or net-worth figure to compute a portfolio % from — so
# unlike the 13F-based manager tables, "position size" here is an estimate
# built by accumulating each disclosed transaction's range midpoint over
# time. See congress_trades.py's module docstring for the full caveat.
_POL_MONEY_FORMAT = Format(precision=0, scheme=Scheme.fixed, group=True)
_POL_COUNT_FORMAT = Format(precision=0, scheme=Scheme.fixed)

# Top Buys/Sells: one "$1K – $15K" range column (amount_range, see
# _politician_move_row_to_record) instead of separate low/high columns --
# same format as the Most Recent Trades card.
def _politician_move_columns(amount_label):
    return [
        {"name": "Ticker", "id": "ticker"},
        {"name": "Type", "id": "transaction_type"},
        {"name": "Date", "id": "transaction_date"},
        {"name": amount_label, "id": "amount_range"},
    ]


POLITICIAN_INCREASE_COLUMNS = _politician_move_columns("Amount Bought ($)")
POLITICIAN_DECREASE_COLUMNS = _politician_move_columns("Amount Sold ($)")
POLITICIAN_POSITIONS_COLUMNS = [
    {"name": "Ticker", "id": "ticker"},
    {"name": "Est. Net Value ($)", "id": "net_estimated_value", "type": "numeric", "format": _POL_MONEY_FORMAT},
    {"name": "Total Bought ($)", "id": "total_bought", "type": "numeric", "format": _POL_MONEY_FORMAT},
    {"name": "Total Sold ($)", "id": "total_sold", "type": "numeric", "format": _POL_MONEY_FORMAT},
    {"name": "Transactions", "id": "transaction_count", "type": "numeric", "format": _POL_COUNT_FORMAT},
    {"name": "Last Transaction", "id": "last_transaction_date"},
]
_POLITICIAN_COLUMN_WIDTHS = {
    "ticker": "90px",
    "transaction_type": "110px",
    "transaction_date": "100px",
    "amount_range": "150px",
    "net_estimated_value": "130px",
    "total_bought": "120px",
    "total_sold": "110px",
    "transaction_count": "100px",
    "last_transaction_date": "120px",
}
_POLITICIAN_TABLE_STYLE = dict(
    style_table={"overflowX": "auto", "backgroundColor": _MANAGER_TABLE_BG},
    style_cell=_MANAGER_TABLE_CELL_STYLE,
    style_cell_conditional=[
        # maxWidth + wrapping: a President's trade without a resolved
        # ticker shows the security's full name here (see
        # president_trades.to_transactions), which would otherwise widen
        # the column enough to push the others off-screen.
        {"if": {"column_id": "ticker"}, "textAlign": "left", "color": _SECURITY_TEXT_COLOR,
         "maxWidth": "200px", "whiteSpace": "normal", "overflowWrap": "anywhere"},
    ] + [
        {"if": {"column_id": col_id}, "minWidth": width, "width": width}
        for col_id, width in _POLITICIAN_COLUMN_WIDTHS.items()
    ],
    style_header=_MANAGER_TABLE_HEADER_STYLE,
    style_data={"backgroundColor": _MANAGER_TABLE_BG},
    style_data_conditional=_POL_CONDITIONALS,
)
_POLITICIAN_NOTE = ("Every ticker with disclosed activity, ranked by estimated net position, built "
                     "by accumulating the midpoint of each disclosed buy (+) and sell (-) over all "
                     "available filing history. Amounts are disclosed dollar RANGES (STOCK Act "
                     "filings don't require exact figures), so position sizes below are estimates "
                     "built from the midpoint of each disclosed transaction and are approximations.")
_PRESIDENT_NOTE = ("Stocks and ETFs only, from the President's OGE Form 278-T periodic transaction "
                   "reports (bonds and cash funds are left out). His assets are held in a trust "
                   "managed by others. Filings are posted 30+ days after the trades, and the "
                   "scanned PDFs are read by machine, so a few tickers or dates may be off; "
                   "securities that couldn't be matched to a ticker are listed by name. Amounts "
                   "are disclosed dollar ranges, so positions are estimates built from each "
                   "trade's midpoint and only cover the period shown above.")
_POLITICIAN_POSITION_FILTERS = [
    ("net_estimated_value", "Est. Net Value ($)"),
    ("total_bought", "Total Bought ($)"),
    ("total_sold", "Total Sold ($)"),
    ("transaction_count", "Transactions"),
]
_POLITICIAN_FILTER_FIELDS = [field for field, _label in _POLITICIAN_POSITION_FILTERS]

# Cross-chamber summary tables (above the House/Senate nav): "member" is
# the blue left-aligned column here instead of "ticker"/"issuer".
_CHAMBER_LABELS = {"house": "House", "senate": "Senate"}
# The daily refresh keeps the last good Senate data when the Senate's
# disclosure site refuses it (see build_congress_snapshot.py) -- say so once
# it's more than a couple of days behind the House data.
_SENATE_STALE_AFTER_DAYS = 2


def _senate_stale_note():
    try:
        as_of = date.fromisoformat(load_activity_summary_snapshot().get("senate_as_of") or "")
    except (OSError, ValueError, TypeError):
        return None
    if (date.today() - as_of).days <= _SENATE_STALE_AFTER_DAYS:
        return None
    return html.P(f"Senate trades as of {as_of:%b} {as_of.day}, {as_of.year}",
                  style={**_PARA_STYLE, "fontSize": "13px", "color": "var(--text)"})


_ACTIVITY_WINDOW_NOTE = (
    "Covers filings from roughly the last 6 months across every current House member and "
    "senator. Does not include activity before elected to office therefore portfolio values "
    "may be negative."
)


_POSITION_CHIPS = [
    ("all", "All"),
    ("new", "New positions"),
    ("added", "Added"),
    ("trimmed", "Trimmed"),
    ("big", "> 1% of fund"),
]


def _position_chip_style(active):
    return {
        "fontSize": "12px", "padding": "5px 10px", "borderRadius": "999px", "cursor": "pointer",
        "whiteSpace": "nowrap",
        "border": f"1px solid {'var(--up)' if active else 'var(--border)'}",
        "backgroundColor": "rgba(76,195,138,0.12)" if active else "transparent",
        "color": "var(--up)" if active else "var(--body-text)",
    }


def _manager_tracker_children():
    top_buy_companies = load_ticker_map(_session)
    # Both card lists, keyed by Sort By value.
    top_buys = load_top_buys()
    top_buy_records = {
        value: [_top_buy_row_to_record(r, top_buy_companies) for r in top_buys.get(list_key) or []]
        for value, (_label, _note, list_key) in _TOP_BUYS_SORTS.items()
    }
    return [
        html.H2("Investment Manager Tracker", style=_HEADER_STYLE),
        # Headlines (left) and Best Performing Funds (right), half the
        # width each on desktop; phones stack them, Headlines first (see
        # .hl-row in custom.css). The returns card stretches to the
        # Headlines column's height so both cards end level; each column's
        # explanatory note sits under its card.
        html.Div(
            className="hl-row",
            children=[
                html.Div(
                    className="hl-col",
                    children=[
                        html.H3("Highlights", style=_HEADER_STYLE),
                        _build_headlines_carousel(top_buys.get("headlines"), top_buy_companies),
                        html.P(_HEADLINES_NOTE, className="hl-col-note", style=_PARA_STYLE),
                    ],
                ),
                html.Div(
                    className="hl-col",
                    children=[
                        html.H3("Best Performing Funds Latest Quarter", style=_HEADER_STYLE),
                        # Scrolls like the Companies tab's Top Gainers/Losers
                        # cards: the first _BEST_RETURNS_PAGE_SIZE rows, then
                        # another page each time the card is scrolled near its
                        # bottom (best-returns-scroll-poll below), up to the 50
                        # precomputed. Its height (see #best-returns-card in
                        # custom.css) is under ten rows so the first page
                        # always overflows -- otherwise there'd be nothing to
                        # scroll.
                        html.Div(
                            id="best-returns-card",
                            style={"backgroundColor": "var(--card-bg)", "border": "1px solid var(--border)",
                                   "borderRadius": "14px", "padding": "0 20px", "overflowY": "auto"},
                            children=html.Div(
                                id="best-returns-container",
                                children=_render_best_return_rows(_BEST_RETURNS_PAGE_SIZE,
                                                                  top_buys.get("best_returns")),
                            ),
                        ),
                        html.P(_best_returns_note(top_buys.get("best_returns")), className="hl-col-note",
                               style=_PARA_STYLE),
                    ],
                ),
            ],
        ),
        html.H3("Top Buys From Largest Managers", style={**_HEADER_STYLE, "marginTop": "56px"}),
        html.Div(
            style={"display": "flex", "justifyContent": "space-between", "alignItems": "center",
                   "gap": "8px 16px", "flexWrap": "wrap", "marginBottom": "12px"},
            children=[
                html.P(_TOP_BUYS_NOTE, id="top-buys-note",
                       style={**_PARA_STYLE, "fontSize": "13px", "margin": "0"}),
                html.Div(
                    style={"display": "flex", "alignItems": "center", "gap": "8px"},
                    children=[
                        html.Span("Sort by", style={"fontSize": "12px", "color": "var(--body-text)"}),
                        # Same pill toggle as the Companies tab's Single
                        # Stock/Compare switch. sort_top_buys (below)
                        # re-orders the cards from top-buys-records.
                        dcc.Tabs(
                            id="top-buys-sort",
                            value="conviction",
                            mobile_breakpoint=0,
                            style={**_NAV_CONTAINER_STYLE, "marginTop": "0"},
                            children=[dcc.Tab(label=label, value=value,
                                              style={**_NAV_TAB_STYLE, "padding": "6px 12px", "fontSize": "12px"},
                                              selected_style={**_NAV_TAB_SELECTED_STYLE, "padding": "6px 12px",
                                                              "fontSize": "12px"})
                                      for value, (label, _note, _list) in _TOP_BUYS_SORTS.items()],
                        ),
                    ],
                ),
            ],
        ),
        html.Div(
            id="top-buys-table-container",
            style={"display": "flex", "gap": "10px", "overflowX": "auto", "paddingBottom": "6px"},
            children=_top_buys_strip(top_buy_records["conviction"]),
        ),
        *_smart_money_section(top_buys.get("smart_money"), top_buy_companies),
        # Both lists' records, so sort_top_buys can swap between them
        # without another round trip for the data.
        dcc.Store(id="top-buys-records", data=top_buy_records),
        # The link clicked in a Highlights / Top Buys card, {"kind":
        # "company" | "manager", "key", "at"} -- set by custom.js, since
        # those cards are HTML (see _cards_block).
        dcc.Store(id="hl-link-click", data=None),
        dcc.Store(id="best-returns-records", data=top_buys.get("best_returns") or []),
        dcc.Store(id="best-returns-visible-count", data=_BEST_RETURNS_PAGE_SIZE),
        dcc.Interval(id="best-returns-scroll-poll", interval=1200, n_intervals=0),
        html.Hr(style=_SECTION_DIVIDER_STYLE),
        html.H3("Look Up a Manager", id="lookup-manager-heading", style=_LOOKUP_HEADING_STYLE),
        html.Div(
            className="lookup-search-row",
            style={"display": "flex", "gap": "12px", "alignItems": "flex-end", "flexWrap": "wrap"},
            children=[
                html.Div(
                    className="manager-search-wrap",
                    style={"position": "relative"},
                    children=[
                        html.Label("Investment manager name"),
                        dcc.Input(id="manager-input", type="text", value=_DEFAULT_MANAGER,
                                  placeholder="e.g. Berkshire Hathaway",
                                  autoComplete="off", n_submit=0,
                                  style={"width": "260px", "display": "block", "color": "var(--text)"}),
                        html.Div(id="manager-suggestions", style=_SUGGESTIONS_CONTAINER_STYLE),
                    ],
                ),
                _watchlist_add_button("watchlist-add-manager"),
                # Past quarters for the loaded manager -- see
                # sync_manager_quarter_options/load_manager_quarter.
                # marginLeft auto pushes it to the row's right end.
                html.Div(
                    id="manager-quarter-wrap",
                    style={"marginLeft": "auto"},
                    children=[
                        html.Label("Quarter"),
                        dcc.Dropdown(id="manager-quarter", options=[], value=None, clearable=False,
                                     searchable=False, placeholder="—",
                                     style={"width": "190px", "color": "var(--text)"}),
                    ],
                ),
            ],
        ),
        html.Div(id="manager-candidates", style={"marginTop": "8px"}),
        dcc.Download(id="download-positions-csv"),
        dcc.Store(id="position-filter-chip", data="all"),
        # One card (.mgr-* in custom.css): who the manager is and key
        # figures, then Top Buys | Top Sells, then the positions table.
        html.Div(className="mgr-card", children=[
            html.Div(className="mgr-head", children=[
                html.Div(className="mgr-id", children=dcc.Loading(
                    custom_spinner=html.Div(className="spinner"),
                    children=html.Div(id="manager-status-msg", style={"whiteSpace": "pre-wrap"}),
                )),
                # Filled in by generate_manager/select_manager_candidate
                # once a manager's loaded.
                html.Div(id="manager-summary-tiles", className="mgr-stats"),
            ]),
            html.Div(className="mgr-moves", children=[
                html.Div([
                    html.H3("Top Buys", id="manager-increases-heading", className="mgr-moves-title",
                            title=_MANAGER_NOTE),
                    html.Div(id="increases-table-container"),
                ]),
                html.Div([
                    html.H3("Top Sells", id="manager-decreases-heading", className="mgr-moves-title",
                            title=_MANAGER_NOTE),
                    html.Div(id="decreases-table-container"),
                ]),
            ]),
            # Filter chips apply instantly (no Calculate step) -- "All" doubles
            # as the old "Clear Filters" button, since it's just another chip.
            html.Div(className="mgr-filters", children=[
                html.Span("Show", style={"fontSize": "12px", "color": "var(--body-text)", "marginRight": "4px"}),
                *[
                    html.Div(label, id=f"chip-{key}", n_clicks=0, style=_position_chip_style(key == "all"))
                    for key, label in _POSITION_CHIPS
                ],
                html.Button("Export CSV", id="download-positions-btn", n_clicks=0, disabled=True,
                            style={"marginLeft": "auto", "fontSize": "12px"}),
            ]),
            dash_table.DataTable(
                id="all-positions-table",
                columns=ALL_POSITIONS_COLUMNS,
                data=[],
                # True so a click on a resolved-ticker "issuer" cell (see
                # the active_cell handling alongside select_global_search_
                # result) registers at all -- see the css override below
                # for why this doesn't bring back DataTable's default
                # selection-box look.
                cell_selectable=True,
                page_action="none",
                fixed_rows={"headers": True},
                # fixed_columns (freezing Security) is switched on for
                # mobile only -- see its viewport-is-mobile callback.
                # "native" sort puts a null ΔShares/ΔValue % ("New"
                # position) last regardless of ascending/descending
                # — "custom" hands sorting to the clientside
                # callback below instead, which treats null as
                # larger than any number so New positions sort
                # first when descending, last when ascending.
                sort_action="custom",
                sort_by=[],
                css=[
                    {"selector": 'td[data-dash-column="issuer"]:hover',
                     "rule": "color: var(--text) !important;"},
                    # DataTable's built-in active/selected-cell highlight
                    # (a hotpink border + reddish fill) is meant for
                    # selecting/copying data, not a click-to-navigate
                    # ticker link -- see holdings-table's identical
                    # override above for why every cell's colors are
                    # force-reset unconditionally rather than just the
                    # selected one.
                    {"selector": "td.dash-cell",
                     "rule": f"background-color: {_MANAGER_TABLE_BG} !important; "
                             "border-color: var(--border) !important; "
                             "outline-color: var(--border) !important;"},
                    {"selector": 'td[data-dash-column="issuer"]',
                     "rule": "text-decoration-skip-ink: none !important;"},
                ],
                **{**_MANAGER_TABLE_STYLE,
                   "style_table": {**_MANAGER_TABLE_STYLE["style_table"],
                                    "maxHeight": "600px", "overflowY": "auto"},
                   # Only an "issuer" cell with a resolved_ticker (a
                   # hidden field, not in ALL_POSITIONS_COLUMNS -- see
                   # _all_positions_row_to_record) reads as a link; most
                   # bond/preferred/foreign-ADR holdings don't resolve
                   # one and stay plain, unclickable text.
                   "style_data_conditional": _MANAGER_TABLE_STYLE["style_data_conditional"] + [
                       {"if": {"column_id": "issuer", "filter_query": '{resolved_ticker} != ""'},
                        "textDecoration": "underline", "cursor": "pointer"},
                   ]},
            ),
        ]),
        dcc.Store(id="suppress-next-manager-suggestions", data=False),
        dcc.Store(id="manager-search-debounced", data=""),
        # Infinite scroll for the positions table: only the first
        # _POSITIONS_PAGE_SIZE rows of the full result ever reach the
        # table's own data prop; scrolling near the bottom polls (see
        # scroll-poll-interval below) and grows the visible slice.
        dcc.Store(id="all-positions-full", data=[]),
        dcc.Store(id="all-positions-visible-count", data=_POSITIONS_PAGE_SIZE),
        # Set alongside all-positions-full so download_positions knows
        # whether that list is the real, complete one or the precomputed
        # snapshot's position-capped version (see
        # thirteenf.build_top_managers) -- {"cik": int, "truncated": bool}.
        dcc.Store(id="manager-positions-meta", data=None),
        # Every tick — even a no-op one — makes Dash briefly touch the
        # app's root DOM for its loading-state bookkeeping, which at 400ms
        # was fast enough to read as a visible flicker across the whole
        # page. 1200ms is still well under human "instant" scroll-loading
        # expectations but cuts that churn to a third.
        dcc.Interval(id="scroll-poll-interval", interval=1200, n_intervals=0),
    ]


# "president" isn't a chamber, but rides the same tab/dropdown/key
# machinery (see president_trades.py) -- a one-entry roster.
_CHAMBER_ROSTER_FN = {"house": list_all_house_members, "senate": list_all_senators,
                      "president": lambda session=None: [PRESIDENT_CANDIDATE]}
_CHAMBER_DEFAULT_KEY_PREFIX = {"house": "house|Pelosi|", "senate": "", "president": ""}


# What the Managers view opens on.
_DEFAULT_MANAGER = "Berkshire Hathaway"
_DEFAULT_MANAGER_CIK = "1067983"
_PRESIDENT_SLUG = "donald-trump"


def _manager_route(cik):
    """What the URL needs to know about a manager (see "URL routing")."""
    return {"slug": seo_pages.manager_slug(cik), "is_default": str(cik) == _DEFAULT_MANAGER_CIK}


def _politician_route(key):
    """Same, for a "chamber|last|first" key."""
    if not key:
        return None
    slug = _PRESIDENT_SLUG if key.startswith("president|") else seo_pages.politician_slug(key)
    _, last, first = key.split("|", 2)
    return {"slug": slug, "name": f"{first} {last}".strip(),
            "is_default": key.startswith(_CHAMBER_DEFAULT_KEY_PREFIX["house"])}


def _route_politician_key(route):
    """The member a URL asks for, as a "chamber|last|first" key, or None."""
    if not route or route.get("view") != "politician" or not route.get("load"):
        return None
    if not route.get("id"):
        return _politician_dropdown_options("house")[1]
    if route["id"] == _PRESIDENT_SLUG:
        return _politician_dropdown_key(PRESIDENT_CANDIDATE)
    return seo_pages.politician_key(route["id"])


def _politician_dropdown_key(c):
    return f"{c['chamber']}|{c['last']}|{c['first']}"


def _politician_dropdown_options(chamber):
    roster = _CHAMBER_ROSTER_FN[chamber](session=_session)
    options = [
        {
            "label": f"{c['display']} ({c['state_dst']})" if c["state_dst"] else c["display"],
            "value": _politician_dropdown_key(c),
        }
        for c in roster
    ]
    default_prefix = _CHAMBER_DEFAULT_KEY_PREFIX.get(chamber, "")
    default_value = next((o["value"] for o in options if o["value"].startswith(default_prefix)), None)
    if default_value is None and options:
        default_value = options[0]["value"]
    return options, default_value


def _search_all_members(query, limit=5):
    """Search both chambers' rosters by first/last name substring, for the
    sidebar's cross-tracker search box -- same matching/ranking logic as
    congress_trades.search_politicians, just across both chambers instead
    of House only (that function predates the Senate roster and isn't
    otherwise used)."""
    q = query.strip().lower()
    if not q:
        return []
    roster = (list_all_house_members(session=_session) + list_all_senators(session=_session)
              + [PRESIDENT_CANDIDATE])
    candidates = [
        c for c in roster
        if q in c["last"].lower() or q in c["first"].lower() or q in f"{c['first']} {c['last']}".lower()
    ]

    def rank(c):
        last = c["last"].lower()
        full = f"{c['first']} {c['last']}".lower()
        if last == q:
            return (0, last)
        if last.startswith(q):
            return (1, last)
        if full.startswith(q):
            return (2, last)
        return (3, last)

    candidates.sort(key=rank)
    return candidates[:limit]


def _politician_tracker_children(initial_pending=None):
    # initial_pending ("chamber|last|first", from pending-member-selection)
    # lets build_politician_panel seed the correct chamber/member in this
    # one synchronous build instead of defaulting to House and relying on
    # apply_pending_politician_selection to correct it afterward -- on a
    # first-ever visit (e.g. a cross-chamber pick like McConnell via
    # global search before Politicians has ever been opened), that
    # after-the-fact correction raced this panel's own build with no
    # ordering guarantee, so the hardcoded House default could win and
    # leave the chamber tab stuck on House even though the member/dropdown
    # ended up right (confirmed matches the reported symptom).
    initial_chamber = initial_pending.split("|", 1)[0] if initial_pending else "house"
    options, default_value = _politician_dropdown_options(initial_chamber)
    value = initial_pending if initial_pending else default_value
    return [
        html.H2("Politician Tracker", style=_HEADER_STYLE),
        html.P(_ACTIVITY_WINDOW_NOTE, style={**_PARA_STYLE, "fontSize": "13px", "marginTop": "32px"}),
        _senate_stale_note(),
        dcc.Loading(
            custom_spinner=html.Div(className="spinner"),
            # dcc.Loading's default overlay_style hides its children
            # (visibility:hidden) for as long as any callback outputting
            # into them is in flight -- fine for a component that only
            # loads once, but render_trade_rows/render_leaderboard_rows
            # also fire on every scroll-triggered "load more" increment
            # (see recent-trades-scroll-poll/congress-leaderboard-scroll-
            # poll below), so without this override the already-visible
            # rows would black out (revealing the page's own dark
            # background underneath) on every such reload, not just the
            # first one.
            overlay_style={"visibility": "visible"},
            children=html.Div(
                style={"display": "flex", "gap": "48px", "flexWrap": "wrap"},
                children=[
                    html.Div(
                        style={"flex": "1 1 420px", "minWidth": "0", "backgroundColor": "var(--card-bg)",
                               "border": "1px solid var(--border)", "borderRadius": "14px",
                               "padding": "0 20px 16px", "maxHeight": "480px", "overflowY": "auto"},
                        children=[
                            html.H3("Most Recent Trades (All Members)", style=_STICKY_CARD_TITLE_STYLE),
                            html.Div(id="recent-trades-container"),
                        ],
                    ),
                    html.Div(
                        style={"flex": "1 1 420px", "minWidth": "0", "backgroundColor": "var(--card-bg)",
                               "border": "1px solid var(--border)", "borderRadius": "14px",
                               "padding": "0 20px 16px", "maxHeight": "480px", "overflowY": "auto"},
                        children=[
                            html.H3("Largest Est. Portfolio Value (All Members)", style=_STICKY_CARD_TITLE_STYLE),
                            html.Div(id="congress-leaderboard-container"),
                        ],
                    ),
                ],
            ),
        ),
        # Recent Trades/Leaderboard load incrementally, same reasoning and
        # mechanism as All Equity Positions' scroll-poll-interval
        # (dash_app.py, _manager_tracker_children) -- see
        # load_activity_summary/render_trade_rows/render_leaderboard_rows
        # and the two scroll-poll clientside callbacks below. The *-records
        # stores hold the full, already-sorted dataset; only a growing
        # prefix of each ever gets built into actual row components.
        dcc.Store(id="recent-trades-records", data=[]),
        dcc.Store(id="recent-trades-visible-count", data=_ACTIVITY_PAGE_SIZE),
        dcc.Interval(id="recent-trades-scroll-poll", interval=1200, n_intervals=0),
        dcc.Store(id="congress-leaderboard-records", data=[]),
        dcc.Store(id="congress-leaderboard-visible-count", data=_ACTIVITY_PAGE_SIZE),
        dcc.Interval(id="congress-leaderboard-scroll-poll", interval=1200, n_intervals=0),
        # pending-member-selection lives in app.layout's global scope now,
        # not here -- see there for why. Set by select_member_from_summary
        # when a row click needs to switch chambers first;
        # update_politician_roster (triggered by that chamber switch)
        # consumes it instead of falling back to that chamber's default
        # member, then clears it.
        html.Hr(style=_SECTION_DIVIDER_STYLE),
        html.H3("Look Up a Politician", id="lookup-member-heading", style=_LOOKUP_HEADING_STYLE),
        dcc.Tabs(
            id="politician-chamber-tabs",
            value=initial_chamber,
            mobile_breakpoint=0,
            style=_NAV_CONTAINER_STYLE,
            children=[
                dcc.Tab(label="House of Representatives", value="house",
                        style=_NAV_TAB_STYLE, selected_style=_NAV_TAB_SELECTED_STYLE),
                dcc.Tab(label="Senate", value="senate",
                        style=_NAV_TAB_STYLE, selected_style=_NAV_TAB_SELECTED_STYLE),
                dcc.Tab(label="President", value="president",
                        style=_NAV_TAB_STYLE, selected_style=_NAV_TAB_SELECTED_STYLE),
            ],
        ),
        html.Div(
            className="lookup-search-row",
            style={"display": "flex", "gap": "12px", "alignItems": "flex-end", "flexWrap": "wrap",
                   "marginTop": "16px"},
            children=[
                html.Div(
                    children=[
                        html.Label("Politician"),
                        dcc.Dropdown(
                            id="politician-input",
                            options=options,
                            value=value,
                            clearable=False,
                            searchable=True,
                            style={"width": "320px", "color": "var(--text)"},
                        ),
                    ],
                ),
                _watchlist_add_button("watchlist-add-politician"),
            ],
        ),
        dcc.Loading(
            custom_spinner=html.Div(className="spinner"),
            children=html.Div(id="politician-status-msg", style={"marginTop": "16px", "whiteSpace": "pre-wrap"}),
        ),
        # President only (empty for members of Congress) -- see
        # _president_summary_tiles.
        html.Div(id="president-summary-tiles",
                 style={"display": "grid", "gridTemplateColumns": "repeat(auto-fit, minmax(150px,1fr))",
                        "gap": "10px", "marginTop": "16px"}),
        html.P(_POLITICIAN_NOTE, id="politician-note",
               style={**_PARA_STYLE, "fontSize": "13px", "marginTop": "24px"}),
        html.Div(
            style={"display": "flex", "gap": "24px", "flexWrap": "wrap", "marginTop": "8px"},
            children=[
                html.Div(
                    style={"flex": "1 1 420px", "minWidth": "0"},
                    children=[
                        html.H3("Top Buys (Last 12 Months)", style=_HEADER_STYLE),
                        dash_table.DataTable(id="politician-increases-table", columns=POLITICIAN_INCREASE_COLUMNS,
                                              data=[], cell_selectable=False, **_POLITICIAN_TABLE_STYLE),
                    ],
                ),
                html.Div(
                    style={"flex": "1 1 420px", "minWidth": "0"},
                    children=[
                        html.H3("Top Sells (Last 12 Months)", style=_HEADER_STYLE),
                        dash_table.DataTable(id="politician-decreases-table", columns=POLITICIAN_DECREASE_COLUMNS,
                                              data=[], cell_selectable=False, **_POLITICIAN_TABLE_STYLE),
                    ],
                ),
            ],
        ),
        html.H3("All Equity Positions (Estimated)", style={**_HEADER_STYLE, "marginTop": "40px"}),
        html.Div(
            style={"display": "flex", "flexWrap": "wrap", "gap": "16px", "alignItems": "flex-start",
                   "marginTop": "8px"},
            children=[
                html.Div(
                    style=_FILTER_PANEL_STYLE,
                    children=[
                        html.Div("Filters", style={"color": _HEADER_TEXT_COLOR, "fontWeight": "700",
                                                     "marginBottom": "10px"}),
                        *[
                            html.Div(
                                style={"marginBottom": "10px"},
                                children=[
                                    html.Label(label, style={"color": _BODY_TEXT_COLOR, "fontSize": "12px",
                                                              "display": "block", "marginBottom": "3px"}),
                                    html.Div(
                                        style={"display": "flex", "gap": "4px"},
                                        children=[
                                            dcc.Input(id=f"pol-filter-{field}-min", type="number",
                                                      placeholder="Min", style=_FILTER_INPUT_STYLE),
                                            dcc.Input(id=f"pol-filter-{field}-max", type="number",
                                                      placeholder="Max", style=_FILTER_INPUT_STYLE),
                                        ],
                                    ),
                                ],
                            )
                            for field, label in _POLITICIAN_POSITION_FILTERS
                        ],
                        html.Div(
                            style={"display": "flex", "gap": "6px"},
                            children=[
                                html.Button("Calculate", id="calculate-politician-filters-btn", n_clicks=0,
                                            style={"flex": "1", "fontSize": "12px"}),
                                html.Button("Clear Filters", id="clear-politician-filters-btn", n_clicks=0,
                                            style={"flex": "1", "fontSize": "12px"}),
                            ],
                        ),
                    ],
                ),
                html.Div(
                    # minWidth 280px, not 0 -- see dcf_chart_column's same
                    # fix: paired with a fixed-width sibling (the filter
                    # panel) and flexWrap on the parent, minWidth:0 here
                    # just let the browser shrink this instead of ever
                    # wrapping it below the filter panel on mobile.
                    style={"flex": "1", "minWidth": "280px"},
                    children=dash_table.DataTable(
                        id="politician-positions-table",
                        columns=POLITICIAN_POSITIONS_COLUMNS,
                        data=[],
                        cell_selectable=False,
                        page_action="none",
                        fixed_rows={"headers": True},
                        sort_action="native",
                        **{**_POLITICIAN_TABLE_STYLE,
                           "style_table": {**_POLITICIAN_TABLE_STYLE["style_table"],
                                            "maxHeight": "600px", "overflowY": "auto"}},
                    ),
                ),
            ],
        ),
        dcc.Store(id="politician-positions-full", data=[]),
        # The shown member's URL name -- see "URL routing".
        dcc.Store(id="politician-route", data=None),
    ]


# update_title=None: Dash's default swaps the tab title to "Updating..."
# while any callback is in flight, then back -- with callbacks firing as
# often as they do here (15s price refresh, scroll-driven pagination,
# ...) that made the tab flicker between two titles constantly. Static
# for now, per the user's request.
# suppress_callback_exceptions=True: the Companies/Politicians panels
# are built lazily (see build_company_panel/build_politician_panel
# below) -- their ~80 combined component IDs don't exist in the layout
# Dash validates at startup, only appearing once each panel is first
# visited. Without this, Dash refuses to register any callback that
# references one of those IDs.
# assets_ignore: assets/vendor/plotly-basic-*.min.js is Plotly's own
# "basic" build (scatter/bar/pie -- every trace type this app draws), a
# quarter the size of the full 4.7MB plotly.min.js dcc.Graph would
# otherwise download and evaluate the first time a chart appears (the
# Companies tab) -- several seconds of frozen page on a phone. It's kept
# out of the page's auto-loaded scripts and instead fetched in the
# background once the page is idle (see the end of assets/custom.js),
# so it's usually ready before Companies is ever opened.
_PLOTLY_BASIC_VERSION = "4.1.1"
app = Dash(__name__, update_title=None, suppress_callback_exceptions=True,
           assets_ignore=r"^plotly-basic-.*\.min\.js$")
try:
    from plotly.offline import get_plotlyjs_version
    if get_plotlyjs_version() != _PLOTLY_BASIC_VERSION:
        print(f"WARNING: assets/vendor/plotly-basic-{_PLOTLY_BASIC_VERSION}.min.js doesn't match the installed "
              f"plotly.js {get_plotlyjs_version()} -- replace it with the matching basic bundle "
              f"(https://cdn.plot.ly/plotly-basic-<version>.min.js) and update custom.js's URL.")
except Exception:
    pass
app.title = "Stockpick: Congress Stock Trades & Hedge Fund 13F Tracker"
# Search/social metadata. The whole app lives at one URL ("/") and renders
# client-side, so this <head> is most of what a crawler or link-preview bot
# (Slack, X, iMessage, ...) sees without running the JS bundle.
_SITE_URL = os.environ.get("PUBLIC_BASE_URL", "https://stockpick.io").rstrip("/")
_SITE_DESCRIPTION = ("Track stock trades disclosed by members of Congress under the STOCK Act, "
                     "hedge fund and investment manager 13F holdings, and public company "
                     "financials and valuations.")
_OG_IMAGE = f"{_SITE_URL}/assets/og-image.png"
_SEO_HEAD = f"""<meta name="description" content="{_SITE_DESCRIPTION}">
        <link rel="canonical" href="{_SITE_URL}/">
        <meta name="theme-color" content="#0f0f0e">
        <meta property="og:type" content="website">
        <meta property="og:site_name" content="Stockpick">
        <meta property="og:url" content="{_SITE_URL}/">
        <meta property="og:title" content="{app.title}">
        <meta property="og:description" content="{_SITE_DESCRIPTION}">
        <meta property="og:image" content="{_OG_IMAGE}">
        <meta property="og:image:width" content="1200">
        <meta property="og:image:height" content="630">
        <meta name="twitter:card" content="summary_large_image">
        <meta name="twitter:title" content="{app.title}">
        <meta name="twitter:description" content="{_SITE_DESCRIPTION}">
        <meta name="twitter:image" content="{_OG_IMAGE}">
        <script type="application/ld+json">{json.dumps({
            "@context": "https://schema.org",
            "@type": "WebApplication",
            "name": "Stockpick",
            "url": f"{_SITE_URL}/",
            "description": _SITE_DESCRIPTION,
            "applicationCategory": "FinanceApplication",
            "operatingSystem": "Any",
        })}</script>"""
# Plain HTML/CSS overlay, outside Dash's own React tree entirely -- it
# paints as soon as the browser has parsed this far into the page, not
# waiting on the ~3-4s it otherwise takes for the JS bundle to download,
# hydrate, and build all three trackers' worth of layout (during which
# the page LOOKS loaded but doesn't respond to clicks yet). No
# background color and pointer-events:none -- it's just a reassuring
# spinner on top, not a solid cover; the real (still-frozen) page
# underneath stays visible the whole time, and a click reaches it
# immediately once it's actually ready, without waiting on this
# overlay's own timer. A plain inline <script>, not a Dash callback,
# fades it out after a fixed 3s -- if hydration is still running past
# that on a slow connection, the per-panel spinner (search
# "panel-switch-spinner" below) still covers the remainder on whichever
# tab gets clicked first.
app.index_string = """<!DOCTYPE html>
<html lang="en">
    <head>
        {%metas%}
        <title>{%title%}</title>
        """ + _SEO_HEAD + """
        """ + tracking.PIXEL_HEAD + """
        {%favicon%}
        {%css%}
    </head>
    <body>
        """ + tracking.META_PIXEL_BODY + """
        <div id="initial-load-overlay" style="position:fixed;inset:0;z-index:9999;
             display:flex;align-items:center;justify-content:center;
             pointer-events:none;">
            <div class="spinner"></div>
        </div>
        <script>
            setTimeout(function () {
                var el = document.getElementById("initial-load-overlay");
                if (!el) return;
                el.style.transition = "opacity 0.3s ease";
                el.style.opacity = "0";
                setTimeout(function () { el.remove(); }, 300);
            }, 3000);
        </script>
        {%app_entry%}
        <footer>
            {%config%}
            {%scripts%}
            {%renderer%}
        </footer>
    </body>
</html>"""


# The app's pages share index_string; this points each one's title/canonical
# at itself, or at its crawlable seo_pages.py version where there is one.
_TICKER_PATH_RE = re.compile(r"/companies/([A-Za-z0-9.\-]{1,12})")


def _page_head(path):
    """(title, canonical path) of an app URL."""
    path = path.rstrip("/")
    if path == "/companies":
        return "Company Financials & Valuations | Stockpick", path
    if m := _TICKER_PATH_RE.fullmatch(path):
        ticker = m[1].upper()
        return f"{ticker} Stock Price, Financials & Valuation | Stockpick", f"/companies/{ticker}"
    if path == "/congress":
        return app.title, "/politicians"
    if path.startswith("/managers/"):
        slug = path.removeprefix("/managers/").lower()
        cik = seo_pages.manager_cik(slug)
        if cik and seo_pages.manager_slug(cik) == slug:
            return app.title, f"/manager/{slug}"
    if path.startswith("/politicians/"):
        slug = path.removeprefix("/politicians/").lower()
        if seo_pages.politician_key(slug):
            return app.title, f"/politician/{slug}"
    return app.title, "/"


_base_interpolate_index = app.interpolate_index


def _interpolate_index(**kwargs):
    title, canonical = _page_head(flask.request.path if flask.has_request_context() else "/")
    page = _base_interpolate_index(**{**kwargs, "title": html_lib.escape(title)})
    return (page.replace(f'<link rel="canonical" href="{_SITE_URL}/">',
                         f'<link rel="canonical" href="{_SITE_URL}{canonical}">')
            .replace(f'<meta property="og:url" content="{_SITE_URL}/">',
                     f'<meta property="og:url" content="{_SITE_URL}{canonical}">')
            .replace(f'<meta property="og:title" content="{app.title}">',
                     f'<meta property="og:title" content="{html_lib.escape(title)}">'))


app.interpolate_index = _interpolate_index
# gunicorn's entry point in production is "dash_app:server" -- it imports
# this module and serves this Flask app directly, never calling app.run()
# below, so debug mode (and the dev-tools UI it enables) only ever exist
# for local `python dash_app.py` runs, not the hosted deployment.
server = app.server
# Sessions, /login, /signup, /logout and the users database -- see accounts.py.
_limiter = accounts.init_accounts(server)
cat_chat.init_routes(server, _limiter)
# Crawlable /manager/<slug> and /politician/<slug> pages, their index pages,
# robots.txt and sitemap.xml -- see seo_pages.py.
seo_pages.init_seo_pages(server, _SITE_URL)


# Account pages are reachable from the app, but shouldn't show up as search
# results of their own.
_NOINDEX_PATHS = {"/login", "/signup", "/forgot-password", "/reset-password"}


@server.after_request
def _noindex_account_pages(response):
    if flask.request.path in _NOINDEX_PATHS:
        response.headers["X-Robots-Tag"] = "noindex"
    return response

# Request timing, to see where production time goes (stockpick.io sits
# behind Cloudflare, which blocks automated browsers from measuring it):
#   - every response carries a Server-Timing header with the app's own
#     processing time -- browser DevTools shows it under a request's
#     Timing tab, so a slow request can be split into "in the app" vs.
#     "before it reached the app" (queued for a free worker thread,
#     Cloudflare/network, a worker still starting up);
#   - any request taking over _SLOW_REQUEST_MS is logged to stdout (Render's
#     logs) with which callback it was for, how many requests were in
#     flight at the time, and the worker's memory use.
_SLOW_REQUEST_MS = 1000
_in_flight = 0
_in_flight_lock = threading.Lock()


def _rss_mb():
    """Resident memory of this process in MB (Linux /proc only -- None
    elsewhere, e.g. local Windows runs)."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20
    except (OSError, ValueError, AttributeError):
        return None


@server.before_request
def _start_request_timer():
    global _in_flight
    flask.g.request_started = time.perf_counter()
    with _in_flight_lock:
        _in_flight += 1
        flask.g.in_flight_at_start = _in_flight


@server.after_request
def _log_slow_requests(response):
    global _in_flight
    started = getattr(flask.g, "request_started", None)
    if started is None:
        return response
    with _in_flight_lock:
        _in_flight -= 1
    elapsed_ms = (time.perf_counter() - started) * 1000
    response.headers["Server-Timing"] = f"app;dur={elapsed_ms:.0f}"
    if elapsed_ms >= _SLOW_REQUEST_MS:
        what = flask.request.path
        if what.endswith("_dash-update-component"):
            body = flask.request.get_json(silent=True) or {}
            what = f"callback {str(body.get('output', '?'))[:120]}"
        rss = _rss_mb()
        print(f"SLOW REQUEST {elapsed_ms:.0f}ms: {what} | in flight at start: "
              f"{flask.g.in_flight_at_start} | rss: {f'{rss:.0f}MB' if rss else 'n/a'}", flush=True)
    return response

# Sidebar replaces the old edge-to-edge top nav bar: a fixed 232px rail
# (logo, search stub, tracker nav, theme toggle) beside a scrolling main
# content column. Each panel's own content wrapper still carries its own
# maxWidth/centering (see _APP_CONTENT_STYLE) since the sidebar itself
# doesn't constrain it.
_APP_CONTENT_STYLE = {"maxWidth": "1400px", "margin": "24px auto 60px", "padding": "0 16px"}

_SIDEBAR_SECTION_LABEL_STYLE = {
    "fontSize": "11px", "letterSpacing": "0.08em", "textTransform": "uppercase",
    "color": "var(--body-text)", "padding": "0 10px 8px",
}
# view id -> (nav row id, label, meta badge). Nav order and initial view
# (_DEFAULT_VIEW) are independent choices; both happen to be Managers.
_SIDEBAR_NAV_ITEMS = [
    ("manager", "nav-managers", "Managers", "13F"),
    ("politician", "nav-congress", "Politicians", "PTR"),
    ("company", "nav-companies", "Companies", ""),
]
_DEFAULT_VIEW = "manager"


def _sidebar_nav_row_style(active):
    return {
        "display": "flex", "alignItems": "center", "gap": "10px",
        "padding": "9px 10px", "borderRadius": "7px", "cursor": "pointer",
        "fontSize": "14px", "fontWeight": "500",
        "backgroundColor": "var(--pill-active)" if active else "transparent",
        "color": "var(--text)" if active else "var(--body-text)",
    }


def _sidebar_nav_dot_style(active):
    return {
        "width": "6px", "height": "6px", "borderRadius": "50%", "flex": "0 0 auto",
        "backgroundColor": "var(--accent)" if active else "var(--border)",
    }


# Watchlist: saved in the browser's own localStorage (watchlist-store,
# storage_type="local", same as theme-store) as a list of
# {"kind", "key", "label"} dicts, and when logged in also saved to the
# account (see _watchlist_base / sync_account_on_load).
# key is whatever that tracker needs to reload the item: the ticker for
# "company", the CIK for "manager" (loaded the same way a candidate
# click is, via select_manager_candidate -- re-resolving by name could
# come back ambiguous), and "chamber|last|first" for "politician" (the
# same key politician-input's dropdown uses).
#
# Each row: a short name on the left, and on the right a glanceable status
# filled in a moment later by update_watchlist_metrics -- the day's % change
# for a stock, "new filing" for a manager with a 13F-HR in the last
# _WATCHLIST_RECENT_DAYS, and how many trades a member made in that window.
_WATCHLIST_RECENT_DAYS = 30
_WATCHLIST_METRIC_STYLE = {"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "12px",
                           "color": "var(--body-text)", "flex": "0 0 auto", "whiteSpace": "nowrap"}
# Trailing legal/boilerplate words dropped from manager names for the
# sidebar ("Scion Asset Management, LLC" -> "Scion Asset"); the full name
# stays in the row's hover title.
_MANAGER_NAME_SUFFIXES = {"inc", "llc", "l.l.c", "lp", "l.p", "llp", "ltd", "limited", "corp", "corporation",
                          "co", "company", "plc", "sa", "ag", "gmbh", "management", "mgmt", "&"}


def _watchlist_add_btn_style(on_list):
    return {
        "backgroundColor": "var(--card-bg)",
        "color": "var(--accent)" if on_list else "var(--text)",
        "border": f"1px solid {'var(--accent)' if on_list else 'var(--border)'}",
        "borderRadius": "8px", "padding": "8px 12px", "fontSize": "13px", "fontWeight": "600",
        "cursor": "pointer", "whiteSpace": "nowrap",
    }


def _watchlist_add_button(btn_id):
    # className lets the mobile media query hide it alongside the sidebar
    # list itself (see .watchlist-add-btn in custom.css).
    return html.Button("+ Add to Watchlist", id=btn_id, n_clicks=0, className="watchlist-add-btn",
                       style=_watchlist_add_btn_style(False))


def _watchlist_add_button_state(items, kind, key):
    on_list = bool(key) and any(i["kind"] == kind and i["key"] == key for i in items or [])
    return ("✓ On Watchlist" if on_list else "+ Add to Watchlist"), _watchlist_add_btn_style(on_list)


def _toggle_watchlist_item(items, kind, key, label):
    items = list(items or [])
    remaining = [i for i in items if not (i["kind"] == kind and i["key"] == key)]
    if len(remaining) != len(items):
        return remaining
    return items + [{"kind": kind, "key": key, "label": label}]


def _short_manager_name(name):
    words = name.replace(",", " ").split()
    if name.isupper():  # SEC's all-caps filer names
        words = [w.capitalize() for w in words]
    while len(words) > 1 and words[-1].lower().rstrip(".") in _MANAGER_NAME_SUFFIXES:
        words.pop()
    return " ".join(words) or name


def _watchlist_display_name(item):
    kind, key = item["kind"], item["key"]
    if kind == "company":
        return str(key)
    if kind == "politician":
        chamber, _, rest = str(key).partition("|")
        title = {"senate": "Sen.", "president": "Pres."}.get(chamber, "Rep.")
        return f"{title} {rest.partition('|')[0]}"
    return _short_manager_name(item["label"])


def _render_watchlist_rows(items):
    if not items:
        return html.Div("Nothing saved yet. Use + Add to Watchlist on any lookup.",
                        style={"fontSize": "12px", "color": "var(--body-text)", "padding": "0 10px",
                               "lineHeight": "1.5"})
    rows = []
    for item in items:
        kind, key = item["kind"], item["key"]
        rows.append(html.Div(
            className="watchlist-row",
            style={"display": "flex", "alignItems": "center", "borderRadius": "7px"},
            children=[
                html.Button(
                    id={"type": "watchlist-item", "kind": kind, "key": key},
                    n_clicks=0,
                    title=item["label"],
                    style={"display": "flex", "alignItems": "center", "gap": "10px", "flex": "1",
                           "minWidth": "0", "padding": "7px 10px", "border": "none",
                           "backgroundColor": "transparent", "color": "var(--text)", "cursor": "pointer",
                           "fontSize": "13px", "textAlign": "left", "fontFamily": "inherit"},
                    children=[
                        html.Span(_watchlist_display_name(item),
                                  style={"flex": "1", "minWidth": "0", "overflow": "hidden",
                                         "textOverflow": "ellipsis", "whiteSpace": "nowrap"}),
                        html.Span(id={"type": "watchlist-metric", "kind": kind, "key": key},
                                  style=_WATCHLIST_METRIC_STYLE),
                    ],
                ),
                html.Button(
                    "×",
                    id={"type": "watchlist-remove", "kind": kind, "key": key},
                    n_clicks=0,
                    title="Remove from watchlist",
                    className="watchlist-remove-btn",
                    style={"border": "none", "backgroundColor": "transparent", "color": "var(--body-text)",
                           "cursor": "pointer", "fontSize": "15px", "lineHeight": "1", "padding": "4px 8px"},
                ),
            ],
        ))
    return rows


_ACCOUNT_TEXT_STYLE = {"fontSize": "12px", "color": "var(--body-text)", "lineHeight": "1.5"}


def _render_account_area():
    """Under the sidebar watchlist: a nudge to sign up while logged out.
    Nothing once logged in -- the top-right bar already has the greeting
    and Log out, and the sidebar's vertical space goes to the list."""
    if accounts.current_user.is_authenticated:
        return None
    return html.Div(style=_ACCOUNT_TEXT_STYLE, children=[
        "Saved in this browser only. ",
        html.A("Log in", href="/login"), " or ", html.A("sign up", href="/signup"),
        " for free to save it!",
    ])


_TOP_BAR_BTN_STYLE = {
    "display": "inline-block", "padding": "7px 14px", "borderRadius": "8px", "fontSize": "13px",
    "fontWeight": "600", "fontFamily": "inherit", "textDecoration": "none", "cursor": "pointer",
    "lineHeight": "1.2", "border": "1px solid var(--border)", "backgroundColor": "var(--card-bg)",
    "color": "var(--text)",
}
_TOP_BAR_PRIMARY_BTN_STYLE = {**_TOP_BAR_BTN_STYLE, "border": "1px solid var(--accent)",
                              "backgroundColor": "var(--accent)", "color": "#0f0f0e"}


def _render_top_account_bar():
    """Top-right corner of the main column (desktop only -- see
    #top-account-bar in custom.css): Log in / Sign up, or "Welcome, <name>"
    and Log out."""
    if not accounts.current_user.is_authenticated:
        return [html.A("Log in", href="/login", style=_TOP_BAR_BTN_STYLE),
                html.A("Sign Up for Free!", href="/signup", style=_TOP_BAR_PRIMARY_BTN_STYLE)]
    user = accounts.current_user
    # Accounts from before signup asked for a name fall back to the email.
    greeting = f"Welcome, {user.name}" if user.name else user.email
    # A real <form> POST (not a link) -- see accounts.py's logout route. The
    # CSRF token rides on the submit button itself (a clicked button's
    # name/value are sent with the form) -- Dash has no html.Input for a
    # hidden field.
    return html.Form(
        action="/logout", method="POST",
        style={"display": "flex", "alignItems": "center", "gap": "12px", "margin": "0"},
        children=[
            html.Span(greeting, title=f"{greeting} ({user.email})" if user.name else greeting,
                      style={"fontSize": "14px", "fontWeight": "600", "color": "var(--accent)",
                             "maxWidth": "260px", "overflow": "hidden", "textOverflow": "ellipsis",
                             "whiteSpace": "nowrap"}),
            html.Button("Log out", type="submit", name="csrf_token", value=accounts.generate_csrf(),
                        style=_TOP_BAR_BTN_STYLE),
        ],
    )


def _watchlist_base(local_items):
    """The list a watchlist edit applies to: the account's saved list when
    logged in (another device may have changed it since this page loaded,
    so the browser's copy could be stale), the browser's own otherwise."""
    if accounts.current_user.is_authenticated:
        return accounts.load_watchlist(accounts.current_user.id)
    return local_items or []


def _commit_watchlist(items):
    """Saves items to the account when logged in; returns what
    watchlist-store should hold either way."""
    if accounts.current_user.is_authenticated:
        return accounts.save_watchlist(accounts.current_user.id, items)
    return items


def _build_sidebar():
    nav_rows = [
        html.Div(
            id=row_id,
            n_clicks=0,
            style=_sidebar_nav_row_style(view == _DEFAULT_VIEW),
            children=[
                html.Span(id=f"{row_id}-dot", style=_sidebar_nav_dot_style(view == _DEFAULT_VIEW)),
                html.Span(label, style={"flex": "1"}),
                html.Span(meta, style={"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "11px",
                                        "color": "var(--body-text)"}),
            ],
        )
        for view, row_id, label, meta in _SIDEBAR_NAV_ITEMS
    ]
    return html.Div(
        id="app-sidebar",
        children=[
            html.Div(
                id="sidebar-logo-row",
                style={"display": "flex", "alignItems": "center", "gap": "10px", "padding": "0 8px"},
                children=[
                    html.Div(style={"width": "22px", "height": "22px", "borderRadius": "6px",
                                     "backgroundColor": "var(--accent)"}),
                    html.Div("Stockpick", style={"fontWeight": "700", "fontSize": "17px",
                                                  "letterSpacing": "-0.02em", "color": "var(--text)"}),
                    # Mobile-only twin of #top-account-bar (which lives in
                    # the main column, below this whole stacked sidebar on a
                    # phone) -- same contents, filled by the same callback;
                    # shown/sized by #mobile-account-bar in custom.css.
                    html.Div(id="mobile-account-bar"),
                ],
            ),
            html.Div(
                className="global-search-wrap",
                style={"position": "relative"},
                children=[
                    html.Div(
                        style={"display": "flex", "alignItems": "center", "gap": "8px", "padding": "9px 10px",
                               "border": "1px solid var(--border)", "borderRadius": "8px",
                               "backgroundColor": "var(--card-bg)"},
                        children=[
                            dcc.Input(
                                id="global-search-input", type="text",
                                placeholder="Search ticker, fund, member",
                                autoComplete="off", n_submit=0,
                                # minWidth: flex items (this renders as a
                                # flex child via the wrapper div dcc.Input
                                # puts its style on) default to min-width:
                                # auto, which for a text input means it
                                # won't shrink below its own content's
                                # intrinsic width -- without this override
                                # it was blowing out the whole sidebar's
                                # width on narrow (mobile) viewports.
                                style={"flex": "1", "minWidth": "0", "border": "none",
                                       "backgroundColor": "transparent", "padding": "0", "fontSize": "13px",
                                       "color": "var(--text)", "outline": "none"},
                            ),
                            # id'd (not just styled) so the mobile media
                            # query can hide it -- there's no physical
                            # keyboard shortcut to advertise on a phone.
                            html.Span("⌘K", id="global-search-shortcut-hint",
                                      style={"fontFamily": "'IBM Plex Mono', monospace",
                                             "fontSize": "11px", "padding": "2px 5px",
                                             "border": "1px solid var(--border)", "borderRadius": "4px",
                                             "color": "var(--body-text)"}),
                        ],
                    ),
                    html.Div(id="global-search-suggestions",
                             style={"position": "absolute", "top": "100%", "left": "0", "width": "100%",
                                    "zIndex": "30", "marginTop": "4px"}),
                ],
            ),
            dcc.Store(id="global-search-debounced", data=""),
            html.Div(
                id="sidebar-trackers-section",
                style={"display": "flex", "flexDirection": "column", "gap": "2px"},
                children=[
                    html.Div("Trackers", style=_SIDEBAR_SECTION_LABEL_STYLE),
                    # Its own wrapper (not nav_rows flattened directly into
                    # the column above) so mobile can flip just this list
                    # to a horizontal row -- see #sidebar-trackers-list in
                    # custom.css -- without also dragging the "TRACKERS"
                    # label into that row.
                    html.Div(id="sidebar-trackers-list",
                             style={"display": "flex", "flexDirection": "column", "gap": "2px"},
                             children=nav_rows),
                ],
            ),
            # Filled by render_portfolio_nav from portfolios-store; a row
            # click opens the Portfolio view (see the Portfolios notes).
            html.Div(
                id="sidebar-portfolios-section",
                style={"display": "flex", "flexDirection": "column", "gap": "2px"},
                children=[
                    html.Div(style={**_SIDEBAR_SECTION_LABEL_STYLE, "display": "flex",
                                    "justifyContent": "space-between", "alignItems": "center"},
                             children=[
                                 html.Span("Portfolios"),
                                 html.Button("+", id="pf-new-btn", n_clicks=0, type="button",
                                             title="New portfolio", **{"aria-label": "New portfolio"},
                                             style={"background": "none", "border": "none", "cursor": "pointer",
                                                    "color": "var(--body-text)", "fontSize": "16px",
                                                    "lineHeight": "1", "padding": "0 2px",
                                                    "fontFamily": "inherit"}),
                             ]),
                    html.Div(id="sidebar-portfolios-list",
                             style={"display": "flex", "flexDirection": "column", "gap": "2px"}),
                ],
            ),
            # minHeight 0 + the list's own overflowY: a long watchlist
            # scrolls inside the 100vh sidebar instead of pushing the
            # theme toggle/footer below the fold.
            html.Div(
                id="sidebar-watchlist-section",
                # "expanded" is toggled by the mobile header button below
                # (clientside callback after render_watchlist); desktop
                # ignores it and always shows the list.
                className="",
                style={"display": "flex", "flexDirection": "column", "minHeight": "0", "flex": "0 1 auto"},
                children=[
                    html.Div("Watchlist", id="sidebar-watchlist-label", style=_SIDEBAR_SECTION_LABEL_STYLE),
                    # Phone-only collapsible header (hidden on desktop, see
                    # #watchlist-mobile-toggle in custom.css): "Watchlist  3 v".
                    html.Button(
                        id="watchlist-mobile-toggle", n_clicks=0, type="button",
                        **{"aria-expanded": "false", "aria-controls": "sidebar-watchlist-list"},
                        children=[
                            html.Span("Watchlist", style={"flex": "1", "textAlign": "left"}),
                            html.Span(id="watchlist-mobile-count", className="watchlist-mobile-count"),
                            html.Span("▾", className="watchlist-chevron", **{"aria-hidden": "true"}),
                        ],
                    ),
                    html.Div(id="sidebar-watchlist-list",
                             style={"display": "flex", "flexDirection": "column", "gap": "2px",
                                    "minHeight": "0", "overflowY": "auto"}),
                    # Re-runs update_watchlist_metrics so day returns stay current.
                    dcc.Interval(id="watchlist-refresh", interval=5 * 60 * 1000, n_intervals=0),
                    # Filled in per visitor by sync_account_on_load -- the
                    # layout itself is built once and shared by everyone.
                    html.Div(id="sidebar-account", style={"padding": "10px 10px 0"}),
                ],
            ),
            html.Div(
                id="sidebar-footer",
                style={"marginTop": "auto", "display": "flex", "flexDirection": "column", "gap": "10px"},
                children=[
                    html.Button(
                        "🌙 Dark", id="theme-toggle-btn", n_clicks=0,
                        style={
                            "backgroundColor": "var(--card-bg)", "color": "var(--text)",
                            "border": "1px solid var(--border)", "borderRadius": "8px",
                            "padding": "8px 12px", "fontSize": "13px", "fontWeight": "600",
                            "cursor": "pointer", "width": "100%",
                        },
                    ),
                    # id'd (not just styled) so the mobile media query can
                    # hide it -- freeing up a bit more of the sidebar's
                    # tight vertical space there; desktop keeps it.
                    # Real <a href>s to seo_pages.py's index pages -- the
                    # only links from "/" a crawler can follow to the
                    # per-manager/per-member pages (the nav rows above are
                    # click handlers, not links). Hidden-by-CSS links on
                    # mobile are still followed.
                    html.Div([
                        html.A("All managers", href="/managers", style={"color": "var(--body-text)"}),
                        " · ",
                        html.A("All politicians", href="/politicians", style={"color": "var(--body-text)"}),
                    ],
                             id="sidebar-data-source",
                             style={"fontSize": "11px", "color": "var(--body-text)", "padding": "0 4px",
                                    "lineHeight": "1.5"}),
                ],
            ),
        ],
    )


# ---------------------------------------------------------------------------
# Portfolios
# ---------------------------------------------------------------------------
# A portfolio is a set of holdings -- each a list of buy / sell transactions,
# with an optional target weight -- plus a cash balance and its own
# watchlist of tickers not yet bought. portfolios-store
# (localStorage) holds the list of them, and when logged in the account does
# too (accounts.save_portfolios), the same way the sidebar watchlist works.
# Shape (accounts.clean_portfolios enforces it, and converts the older
# one-buy-per-holding shape):
#   [{"id", "name", "cash", "uc" (tick "Pay from cash" by default),
#     "holdings": [{"t", "target" (% or 0),
#                   "tx": [{"id", "k": "b"|"s", "d", "sh", "px", "sd"}]}],
#     "watch": [ticker, ...]}]
# A transaction's "d" is its trade date (YYYY-MM-DD, or "" when unknown);
# "sh"/"px" are shares and price per share in the share terms of "sd", the
# day it was recorded (see portfolio.py's notes on splits).
# active-portfolio (localStorage too) is the id of the one on screen. All
# the math lives in portfolio.py.
#
# The Portfolio panel is a fourth view beside the three trackers: opened
# from the sidebar's Portfolios list, hidden by any tracker nav or search
# jump (their callbacks also set portfolio-panel's style).

_MONO = "'IBM Plex Mono', monospace"
_PF_MAX_PORTFOLIOS = 20
_PF_CARD_STYLE = {"backgroundColor": "var(--card-bg)", "border": "1px solid var(--border)",
                  "borderRadius": "14px", "overflow": "hidden"}
_PF_CARD_HEAD_STYLE = {"padding": "14px 20px", "display": "flex", "justifyContent": "space-between",
                       "alignItems": "center", "gap": "12px", "flexWrap": "wrap",
                       "borderBottom": "1px solid var(--border)"}
_PF_H2_STYLE = {"margin": "0", "fontSize": "15px", "fontWeight": "600", "color": "var(--text)"}
_PF_CARD_SUB_STYLE = {"fontSize": "12px", "color": "var(--body-text)"}
_PF_LABEL_STYLE = {"fontSize": "11px", "letterSpacing": "0.06em", "textTransform": "uppercase",
                   "color": "var(--body-text)"}
_PF_ROW_LINE = "1px solid var(--border)"
_PF_HIDDEN = {"display": "none"}
# Categorical colors for holdings (allocation bar, row swatches) -- equal
# lightness/chroma, hues spread around the wheel, so none dominates.
_PF_COLORS = [f"oklch(0.72 0.11 {h})" for h in (150, 235, 70, 300, 25, 195, 110, 270, 340, 45)]
_PF_RANGES = [("1D", "1D"), ("1W", "1W"), ("1M", "1M"), ("3M", "3M"), ("6M", "6M"), ("YTD", "YTD"),
              ("1Y", "1Y"), ("3Y", "3Y"), ("ALL", "Max")]
_PF_DEFAULT_RANGE = "1D"
_PF_RANGE_PHRASE = {"1D": "today", "1W": "past week", "1M": "past month", "3M": "past 3 months",
                    "6M": "past 6 months", "YTD": "year to date", "1Y": "past year", "3Y": "past 3 years",
                    "ALL": "since you started"}
_PF_BENCH_COLOR = _COMPARE_COLOR_1
_PF_DIV_GRID = "112px minmax(170px,1fr) 100px 100px 110px"
_PF_CONTRIB_GRID = "minmax(120px,170px) minmax(120px,1fr) 92px 72px"
# Holdings tabs: Open positions, Closed ones, and every transaction.
_PF_OPEN_GRID = "minmax(190px,1.6fr) 76px 84px 84px 96px minmax(104px,1fr) 64px 100px 92px"
_PF_CLOSED_GRID = "minmax(190px,1.6fr) minmax(170px,1fr) 100px 100px 92px 108px"
_PF_TXLIST_GRID = "104px 56px minmax(150px,1fr) 84px 88px 100px 100px 52px"
_PF_LOT_GRID = "52px 112px minmax(150px,1fr) 100px minmax(120px,1fr) 52px"
_PF_TABLE_MIN_WIDTH = "940px"
_PF_WATCH_GRID = "minmax(170px,1.6fr) 84px 76px 64px 120px 92px 24px"
_PF_TABLE_HEAD_STYLE = {"display": "grid", "gap": "12px", "padding": "10px 20px", **_PF_LABEL_STYLE,
                        "borderBottom": _PF_ROW_LINE}
_PF_ROW_STYLE = {"display": "grid", "gap": "12px", "alignItems": "center", "padding": "10px 20px",
                 "borderBottom": _PF_ROW_LINE, "fontSize": "13px"}
_PF_NUM_STYLE = {"fontFamily": _MONO, "textAlign": "right"}
_PF_INPUT_BOX_STYLE = {"display": "flex", "alignItems": "center", "gap": "4px", "padding": "6px 8px",
                       "border": "1px solid var(--border)", "borderRadius": "6px",
                       "backgroundColor": "var(--bg)"}
_PF_BARE_INPUT_STYLE = {"flex": "1", "minWidth": "0", "width": "100%", "background": "transparent",
                        "border": "none", "outline": "none", "color": "var(--text)", "fontFamily": _MONO,
                        "fontSize": "13px", "textAlign": "right", "padding": "0"}
_PF_ICON_BTN_STYLE = {"background": "none", "border": "none", "cursor": "pointer", "color": "var(--body-text)",
                      "fontSize": "15px", "lineHeight": "1", "padding": "0", "fontFamily": "inherit"}
_PF_LINK_BTN_STYLE = {"background": "none", "border": "none", "padding": "0", "cursor": "pointer",
                      "fontFamily": _MONO, "fontWeight": "500", "fontSize": "13px", "color": "var(--text)",
                      "textAlign": "left"}
_PF_SECONDARY_BTN_STYLE = {"fontFamily": "inherit", "fontSize": "12px", "fontWeight": "500", "padding": "6px 10px",
                           "borderRadius": "6px", "cursor": "pointer", "whiteSpace": "nowrap",
                           "backgroundColor": "transparent", "border": "1px solid var(--border)",
                           "color": "var(--text)"}
_PF_PRIMARY_BTN_STYLE = {"fontFamily": "inherit", "fontSize": "13px", "fontWeight": "600", "padding": "7px 14px",
                         "borderRadius": "7px", "cursor": "pointer", "whiteSpace": "nowrap",
                         "backgroundColor": "transparent", "border": "1px solid var(--accent)",
                         "color": "var(--accent)"}


def _pf_segment_style(active, size="13px", pad="6px 12px"):
    return {"padding": pad, "borderRadius": "6px", "cursor": "pointer", "whiteSpace": "nowrap",
            "fontSize": size, "fontFamily": "inherit", "border": "none",
            "backgroundColor": "var(--pill-active)" if active else "transparent",
            "color": "var(--text)" if active else "var(--body-text)"}


def _pf_range_style(active):
    return {**_pf_segment_style(active, "12px", "4px 9px"), "fontFamily": _MONO}


_PF_ALLOC_VIEWS = [("holdings", "Holdings"), ("sector", "Sector"), ("industry", "Industry"), ("type", "Type"),
                   ("inside", "Inside ETFs")]
_PF_ALLOC_BAR_STYLE = {"display": "flex", "height": "12px", "borderRadius": "6px", "overflow": "hidden",
                       "backgroundColor": "var(--card-bg-2)", "gap": "2px"}


def _pf_alloc_view_button(key, label):
    return html.Button(label, id=f"pf-alloc-btn-{key}", n_clicks=0, type="button",
                       style=_pf_segment_style(key == "holdings", "12px", "4px 10px"))


def _pf_loading_text(pad=False):
    return html.Div("Loading…", className="pf-loading-text",
                    style={"fontSize": "12px", "color": "var(--body-text)",
                           **({"padding": "16px 20px"} if pad else {})})


def _pf_card(children, style=None):
    return html.Section(style={**_PF_CARD_STYLE, **(style or {})}, children=children)


def _pf_card_head(title, sub=None, right=None):
    left = html.H2(title, style=_PF_H2_STYLE)
    if sub:
        left = html.Div(style={"display": "flex", "flexDirection": "column", "gap": "2px"},
                        children=[left, html.Span(sub, style=_PF_CARD_SUB_STYLE)])
    return html.Div(style=_PF_CARD_HEAD_STYLE, children=[left] + ([right] if right is not None else []))


def _pf_add_row(input_id, placeholder, suggestions_id, msg_id=None):
    # A dropdown of up to 5 ticker pills under the box (filled by
    # update_portfolio_suggestions; _pf_suggestions_dropdown), shown while
    # focus is inside .pf-search-wrap (custom.css), like the Companies tab's
    # search. Enter adds the best match for whatever's typed.
    return html.Div(
        style={"padding": "14px 20px", "display": "flex", "gap": "10px", "alignItems": "center", "flexWrap": "wrap"},
        children=[
            html.Div(className="pf-search-wrap", style={"position": "relative", "flex": "0 1 320px", "minWidth": "0"},
                     children=[
                         html.Div(className="pf-input-box",
                                  style={**_PF_INPUT_BOX_STYLE, "gap": "8px", "padding": "7px 10px"},
                                  children=[
                                      html.Span("+", style={"color": "var(--body-text)", "fontSize": "14px"}),
                                      dcc.Input(id=input_id, type="text", placeholder=placeholder,
                                                autoComplete="off", n_submit=0, debounce=False,
                                                className="pf-bare-input",
                                                style={**_PF_BARE_INPUT_STYLE, "textAlign": "left"}),
                                  ]),
                         html.Div(id=suggestions_id, className="pf-suggestions",
                                  style={**_SUGGESTIONS_CONTAINER_STYLE, "width": "min(380px, calc(100vw - 48px))"}),
                     ]),
        ] + ([html.Span(id=msg_id, style={"fontSize": "12px", "color": "var(--down)"})] if msg_id else []),
    )


_PF_NAME_CLASS = "pf-name-input pf-bare-input"


def _pf_tab_button(key, label, active):
    return html.Button(label, id=f"pf-tab-{key}", n_clicks=0, type="button", style=_pf_tab_style(active))


def _pf_tab_style(active):
    return {**_pf_segment_style(active, "12px", "5px 10px"), "fontWeight": "500"}


def _pf_kind_style(kind, active):
    """The dialog's Buy / Sell toggle: the chosen side tinted green / red."""
    if not active:
        return _pf_segment_style(False)
    tone = "var(--up)" if kind == "b" else "var(--down)"
    return {**_pf_segment_style(True), "color": tone, "fontWeight": "600",
            "backgroundColor": f"color-mix(in oklab, {tone} 16%, transparent)"}


def _pf_field(label, control, hint_id=None):
    return html.Div(style={"display": "flex", "flexDirection": "column", "gap": "6px", "minWidth": "0"}, children=[
        html.Span(label, style=_PF_LABEL_STYLE), control,
    ] + ([html.Span(id=hint_id, style={"fontSize": "11px", "color": "var(--body-text)", "minHeight": "14px"})]
         if hint_id else []))


def _pf_trade_dialog():
    """The one dialog every buy and sell goes through (see the Trade
    dialog callbacks): opened from the add box, a row's Buy / Sell, a
    transaction's edit, or the watchlist's Buy. Hidden until then."""
    seg = {"display": "flex", "gap": "4px", "padding": "3px", "border": "1px solid var(--border)",
           "borderRadius": "8px"}
    return html.Div(id="pf-tx-modal", className="pf-modal", style=_PF_HIDDEN, children=[
        html.Div(id="pf-tx-backdrop", className="pf-modal-backdrop", n_clicks=0),
        html.Div(className="pf-modal-card", role="dialog", **{"aria-modal": "true", "aria-labelledby": "pf-tx-title"},
                 children=[
            html.Div(style={"display": "flex", "justifyContent": "space-between", "alignItems": "center",
                            "gap": "12px"},
                     children=[
                         html.H2(id="pf-tx-title", style={**_PF_H2_STYLE, "fontSize": "17px"}),
                         html.Button("×", id="pf-tx-close", n_clicks=0, type="button", title="Close",
                                     className="pf-remove-btn", **{"aria-label": "Close"},
                                     style={**_PF_ICON_BTN_STYLE, "fontSize": "20px"}),
                     ]),
            html.Div(style={"display": "flex", "justifyContent": "space-between", "alignItems": "center",
                            "gap": "12px", "flexWrap": "wrap"},
                     children=[
                         html.Div(style={"display": "flex", "flexDirection": "column", "gap": "2px", "minWidth": "0"},
                                  children=[html.Span(id="pf-tx-stock", style={"fontSize": "14px",
                                                                               "fontWeight": "500"}),
                                            html.Span(id="pf-tx-held", style={"fontSize": "12px",
                                                                              "color": "var(--body-text)"})]),
                         html.Div(style=seg, children=[
                             html.Button("Buy", id="pf-tx-buy", n_clicks=0, type="button",
                                         style=_pf_kind_style("b", True)),
                             html.Button("Sell", id="pf-tx-sell", n_clicks=0, type="button",
                                         style=_pf_kind_style("s", False)),
                         ]),
                     ]),
            html.Div(style={"display": "grid", "gridTemplateColumns": "repeat(auto-fit, minmax(170px, 1fr))",
                            "gap": "12px"}, children=[
                _pf_field("Date", dcc.DatePickerSingle(
                    id="pf-tx-date", max_date_allowed=date.today().isoformat(), min_date_allowed="1970-01-01",
                    display_format="MMM D, YYYY", placeholder="Trade date", className="pf-date")),
                _pf_field("Price per share", html.Div(
                    className="pf-input-box", style={**_PF_INPUT_BOX_STYLE, "height": "48px", "padding": "0 10px"},
                    children=[html.Span("$", style={"fontFamily": _MONO, "color": "var(--body-text)"}),
                              dcc.Input(id="pf-tx-price", type="number", min=0, step="any", debounce=False,
                                        className="pf-bare-input", style=_PF_BARE_INPUT_STYLE)]),
                          hint_id="pf-tx-hint"),
            ]),
            html.Div(style={"display": "flex", "flexDirection": "column", "gap": "6px"}, children=[
                html.Div(style={"display": "flex", "justifyContent": "space-between", "alignItems": "center"},
                         children=[
                             html.Span("Quantity", style=_PF_LABEL_STYLE),
                             html.Div(style={**seg, "padding": "2px"}, children=[
                                 html.Button("Shares", id="pf-tx-unit-sh", n_clicks=0, type="button",
                                             style=_pf_segment_style(True, "12px", "3px 9px")),
                                 html.Button("$ amount", id="pf-tx-unit-usd", n_clicks=0, type="button",
                                             style=_pf_segment_style(False, "12px", "3px 9px")),
                             ]),
                         ]),
                html.Div(style={"display": "flex", "gap": "8px", "alignItems": "stretch"}, children=[
                    html.Div(className="pf-input-box", style={**_PF_INPUT_BOX_STYLE, "flex": "1", "height": "48px",
                                                              "padding": "0 10px"},
                             children=[html.Span(id="pf-tx-qty-pre", style={"fontFamily": _MONO,
                                                                           "color": "var(--body-text)"}),
                                       dcc.Input(id="pf-tx-qty", type="number", min=0, step="any", debounce=False,
                                                 className="pf-bare-input", placeholder="0",
                                                 style=_PF_BARE_INPUT_STYLE),
                                       html.Span(id="pf-tx-qty-post", style={"fontFamily": _MONO, "fontSize": "12px",
                                                                            "color": "var(--body-text)"})]),
                    html.Button("Sell all", id="pf-tx-all", n_clicks=0, type="button",
                                style={**_PF_SECONDARY_BTN_STYLE, "display": "none"}),
                ]),
            ]),
            html.Div(id="pf-tx-preview", className="pf-tx-preview"),
            dcc.Checklist(id="pf-tx-cash", options=[{"label": "Pay from cash", "value": "on"}], value=[],
                          className="pf-check", inputStyle={"marginRight": "8px"},
                          labelStyle={"display": "flex", "alignItems": "center", "fontSize": "13px",
                                      "cursor": "pointer"}),
            html.Div(id="pf-tx-split", style={"fontSize": "12px", "color": "var(--body-text)", "lineHeight": "1.5"}),
            html.Div(id="pf-tx-msg", style={"fontSize": "12px", "color": "var(--down)"}),
            html.Div(style={"display": "flex", "justifyContent": "flex-end", "gap": "8px"}, children=[
                html.Button("Cancel", id="pf-tx-cancel", n_clicks=0, type="button", className="pf-header-btn",
                            style={**_PF_SECONDARY_BTN_STYLE, "fontSize": "13px", "padding": "7px 14px"}),
                html.Button("Add buy", id="pf-tx-save", n_clicks=0, type="button", className="pf-save-btn",
                            style={**_PF_PRIMARY_BTN_STYLE, "backgroundColor": "var(--accent)",
                                   "color": "var(--bg)"}),
            ]),
        ]),
        dcc.Store(id="pf-tx-ctx", data=None),
        dcc.Store(id="pf-tx-kind", data="b"),
        dcc.Store(id="pf-tx-unit", data="sh"),
    ])


def _portfolio_panel_children():
    header = html.Header(
        className="pf-header",
        style={"display": "flex", "justifyContent": "space-between", "alignItems": "flex-end", "gap": "16px",
               "flexWrap": "wrap"},
        children=[
            html.Div(style={"display": "flex", "flexDirection": "column", "gap": "6px", "flex": "1 1 320px",
                            "minWidth": "0"},
                     children=[
                         html.Div(id="pf-subtitle", style={"fontSize": "12px", "color": "var(--body-text)",
                                                           "fontFamily": _MONO}),
                         # The name, then its actions right beside it (wrapping
                         # under it on a narrow screen).
                         html.Div(className="pf-title-row",
                                  style={"display": "flex", "alignItems": "center", "gap": "8px 16px",
                                         "flexWrap": "wrap", "minWidth": "0"},
                                  children=[
                             # Read-only until Rename is clicked (see the rename
                             # toggle with the portfolio callbacks; custom.js
                             # focuses and selects it). Saved on Enter, blur or
                             # Save; Escape puts the old name back. As wide as
                             # its text (custom.css) so the buttons sit right
                             # after it; `size` (render_portfolio) is the
                             # fallback where CSS can't size it.
                             dcc.Input(id="pf-name-input", type="text", debounce=True, className=_PF_NAME_CLASS,
                                       maxLength=60, readOnly=True, n_blur=0, n_submit=0,
                                       style={"fontSize": "30px", "fontWeight": "600", "letterSpacing": "-0.025em",
                                              "background": "transparent", "border": "none",
                                              "color": "var(--text)", "padding": "0",
                                              "fontFamily": "inherit", "outline": "none"}),
                             html.Div(style={"display": "flex", "gap": "8px", "alignItems": "center"}, children=[
                                 html.Button("Rename", id="pf-rename-btn", n_clicks=0, type="button",
                                             title="Rename this portfolio", className="pf-header-btn",
                                             style=_PF_SECONDARY_BTN_STYLE),
                                 html.Button("+ New portfolio", id="pf-new-header-btn", n_clicks=0, type="button",
                                             title="Start another portfolio", className="pf-header-btn",
                                             style=_PF_SECONDARY_BTN_STYLE),
                                 dcc.ConfirmDialogProvider(
                                     id="pf-delete-confirm",
                                     message="Delete this portfolio? This can't be undone.",
                                     children=html.Button("Delete", type="button", title="Delete this portfolio",
                                                          className="pf-header-btn",
                                                          style={**_PF_SECONDARY_BTN_STYLE,
                                                                 "color": "var(--body-text)"}),
                                 ),
                             ]),
                         ]),
                     ]),
        ],
    )

    chart = _pf_card(style={"padding": "18px 20px 12px", "display": "flex", "flexDirection": "column", "gap": "10px"},
                     children=[
        html.Div(style={"display": "flex", "justifyContent": "space-between", "alignItems": "flex-start",
                        "gap": "12px", "flexWrap": "wrap"},
                 children=[
                     html.Div(style={"display": "flex", "flexDirection": "column", "gap": "4px"}, children=[
                         html.Span("Portfolio value", id="pf-chart-label", style=_PF_LABEL_STYLE),
                         html.Div(style={"display": "flex", "alignItems": "baseline", "gap": "12px",
                                         "flexWrap": "wrap"},
                                  children=[
                                      html.Span(id="pf-chart-value", style={"fontFamily": _MONO, "fontSize": "28px",
                                                                            "color": "var(--text)"}),
                                      html.Span(id="pf-chart-change", style={"fontFamily": _MONO,
                                                                             "fontSize": "13px"}),
                                  ]),
                         # You vs. the S&P 500 over the range.
                         html.Div(id="pf-chart-bench", style={"fontSize": "12px", "color": "var(--body-text)"}),
                     ]),
                     html.Div(style={"display": "flex", "flexDirection": "column", "alignItems": "flex-end",
                                     "gap": "8px"},
                              children=[
                                  html.Div(style={"display": "flex", "gap": "2px", "flexWrap": "wrap"},
                                           children=[html.Button(label, id=f"pf-range-{key}", n_clicks=0,
                                                                 type="button",
                                                                 style=_pf_range_style(key == _PF_DEFAULT_RANGE))
                                                     for key, label in _PF_RANGES]),
                                  html.Div(style={"display": "flex", "gap": "18px", "fontSize": "12px",
                                                  "color": "var(--body-text)", "whiteSpace": "nowrap",
                                                  "alignItems": "center"},
                                           children=[
                                               html.Span(className="pf-legend-key", children=[
                                                   html.Span(className="pf-legend-line"), "Value"]),
                                               html.Span(className="pf-legend-key", children=[
                                                   html.Span(className="pf-legend-line dashed"), "Net invested"]),
                                               html.Span(className="pf-legend-key",
                                                         title="The same money, put into the S&P 500 (SPY) "
                                                               "on the same days instead",
                                                         children=[html.Span(className="pf-legend-line bench"),
                                                                   "S&P 500"]),
                                               html.Span(["High ", html.Span("—", id="pf-chart-high", style={
                                                   "fontFamily": _MONO, "color": "var(--text)"})]),
                                               html.Span(["Low ", html.Span("—", id="pf-chart-low", style={
                                                   "fontFamily": _MONO, "color": "var(--text)"})]),
                                           ]),
                              ]),
                 ]),
        # The graph starts hidden (an unfilled dcc.Graph draws a white, axis-
        # numbered placeholder) under the app's usual loading spinner; the
        # overlay comes back over the old chart while a new range or
        # portfolio loads (see show_portfolio_chart_loading /
        # update_portfolio_chart).
        html.Div(style={"position": "relative", "minHeight": "240px"}, children=[
            dcc.Graph(id="pf-value-chart", config={"displayModeBar": False, "responsive": True},
                      style=_PF_HIDDEN),
            html.Div("Record a buy to see portfolio value over time.", id="pf-chart-empty",
                     style=_PF_HIDDEN),
            html.Div(id="pf-chart-loading", className="section-loading", style={"display": "flex"},
                     children=html.Div(className="spinner")),
        ]),
        # How the series counts positions -- filled in by
        # update_portfolio_chart.
        html.Div(id="pf-chart-caption", style=_PF_HIDDEN),
        dcc.Store(id="pf-range", data=_PF_DEFAULT_RANGE),
    ])

    tabs = html.Div(style={"display": "flex", "gap": "2px", "padding": "3px", "border": "1px solid var(--border)",
                           "borderRadius": "8px"},
                    children=[_pf_tab_button("open", "Open", True), _pf_tab_button("closed", "Closed", False),
                              _pf_tab_button("all", "Transactions", False), _pf_tab_button("div", "Dividends", False)])

    def tab_panel(key, shown):
        return html.Div(style={"overflowX": "auto", **({} if shown else _PF_HIDDEN)}, id=f"pf-tabpanel-{key}",
                        children=html.Div(id=f"pf-{key}-rows", style={"minWidth": _PF_TABLE_MIN_WIDTH}))

    holdings = _pf_card([
        _pf_card_head("Holdings", right=tabs),
        html.Div(id="pf-note", style=_PF_HIDDEN, children=[
            html.Span(id="pf-note-text"),
            html.Button("×", id="pf-note-dismiss", n_clicks=0, type="button", title="Dismiss",
                        **{"aria-label": "Dismiss"}, style=_PF_ICON_BTN_STYLE),
        ]),
        tab_panel("open", True), tab_panel("closed", False), tab_panel("all", False), tab_panel("div", False),
        _pf_add_row("pf-add-input", "Buy a stock — ticker or company", "pf-add-suggestions", msg_id="pf-add-msg"),
        # Which rows are expanded to show their transactions ("TICKER|tab"
        # keys), kept across re-renders -- see toggle_portfolio_row.
        dcc.Store(id="pf-expanded", data=[]),
        # Which Holdings tab is shown. Only that tab's table is built (see
        # render_portfolio_tab): every component on the page slows down each
        # re-render in the browser, hidden or not.
        dcc.Store(id="pf-tab", data="open"),
    # overflow visible (not the card default): the add box's dropdown hangs
    # below the card's bottom edge. Same for the watchlist card below.
    ], style={"overflow": "visible"})

    watchlist = _pf_card([
        _pf_card_head(
            html.Span(["Watchlist ", html.Span(id="pf-watch-count", style={
                "fontFamily": _MONO, "fontSize": "12px", "fontWeight": "400", "color": "var(--body-text)",
                "marginLeft": "6px"})])),
        html.Div(id="pf-watch-rows"),
        _pf_add_row("pf-watch-input", "Watch a ticker or company", "pf-watch-suggestions", msg_id="pf-watch-msg"),
    ], style={"overflow": "visible"})

    # Stacked beside the tables on wide screens; side by side under them
    # once they wrap below (each card's own 300px basis decides).
    side = html.Div(style={"flex": "1 1 300px", "display": "flex", "flexWrap": "wrap", "gap": "20px",
                           "minWidth": "0", "alignItems": "flex-start"},
                    children=[
                        _pf_card([_pf_card_head("Coming up", sub="Earnings and ex-dividend dates, next 90 days"),
                                  html.Div(id="pf-calendar", children=_pf_loading_text(pad=True))],
                                 style={"flex": "1 1 300px"}),
                        _pf_card([_pf_card_head("Activity on your holdings",
                                                sub="13F moves by tracked funds · Congress trades, last 90 days"),
                                  html.Div(id="pf-activity")], style={"flex": "1 1 300px"}),
                        _pf_card([_pf_card_head("Closest tracked funds",
                                                sub="Weight overlap with each fund's latest 13F"),
                                  html.Div(id="pf-overlap")], style={"flex": "1 1 300px"}),
                    ])

    body = html.Div(id="pf-body", style={"display": "flex", "flexDirection": "column", "gap": "24px"}, children=[
        header,
        chart,
        html.Div(id="pf-stats", style={"display": "grid", "gap": "10px",
                                       "gridTemplateColumns": "repeat(auto-fit, minmax(170px, 1fr))"}),
        # Filled by update_portfolio_chart, for the chart's range.
        _pf_card([
            _pf_card_head(html.Span(["Performance ", html.Span(id="pf-perf-range", style={
                "fontWeight": "400", "color": "var(--body-text)", "marginLeft": "4px"})]),
                sub="Follows the range picked on the chart"),
            html.Div(id="pf-perf-body"),
        ]),
        # Allocation: by holding (render_portfolio, shown at once) or by
        # sector / industry / type / what the ETFs hold (render_portfolio_
        # insights, which needs each ticker's profile), then risk notes.
        _pf_card(style={"overflow": "visible"}, children=[
            html.Div(style={"padding": "18px 20px", "display": "flex", "flexDirection": "column", "gap": "12px"},
                     children=[
                html.Div(style={"display": "flex", "justifyContent": "space-between", "alignItems": "center",
                                "gap": "10px 12px", "flexWrap": "wrap"},
                         children=[
                    html.H2("Allocation", style=_PF_H2_STYLE),
                    html.Div(className="pf-seg", style={"display": "flex", "gap": "2px", "flexWrap": "wrap"},
                             children=[html.Span(_pf_alloc_view_button(k, label), id=f"pf-alloc-wrap-{k}",
                                                 style=_PF_HIDDEN if k == "inside" else None)
                                       for k, label in _PF_ALLOC_VIEWS]),
                ]),
                html.Div(id="pf-alloc-view-holdings", style={"display": "flex", "flexDirection": "column",
                                                             "gap": "12px"}, children=[
                    html.Div(id="pf-alloc-bar", style=_PF_ALLOC_BAR_STYLE),
                    html.Div(id="pf-alloc-legend", style={"display": "flex", "flexWrap": "wrap", "gap": "8px 18px"}),
                    html.Span(id="pf-alloc-note", style={"fontSize": "12px"}),
                ]),
                # Only the view picked is built (render_portfolio_alloc_view),
                # like the Holdings tabs.
                *[html.Div(id=f"pf-alloc-view-{k}", style=_PF_HIDDEN, children=_pf_loading_text())
                  for k, _label in _PF_ALLOC_VIEWS if k != "holdings"],
                dcc.Store(id="pf-alloc-view", data="holdings"),
            ]),
            html.Div(style={"borderTop": _PF_ROW_LINE, "padding": "14px 20px 16px", "display": "flex",
                            "flexDirection": "column", "gap": "10px"}, children=[
                html.Span("Worth knowing", style=_PF_LABEL_STYLE),
                html.Div(id="pf-risk", children=_pf_loading_text()),
            ]),
        ]),
        html.Div(style={"display": "flex", "flexWrap": "wrap", "gap": "20px", "alignItems": "flex-start"}, children=[
            # 940px basis: the holdings table's full width -- below that the
            # side cards wrap underneath instead of squeezing it.
            html.Div(style={"flex": "2 1 940px", "minWidth": "0", "display": "flex", "flexDirection": "column",
                            "gap": "20px"},
                     children=[holdings, watchlist]),
            side,
        ]),
    ])
    empty = html.Div(id="pf-empty", style=_PF_HIDDEN, children=[
        html.H1("Portfolios", style={"margin": "0 0 8px", "fontSize": "30px", "fontWeight": "600"}),
        html.P("Track what you own: every buy and sell, average cost, realized and unrealized gains, dividends "
               "and cash — plus what tracked funds and members of Congress are doing in the same stocks. You can "
               "also start one from + Add to list on any stock in Companies.",
               style={"color": "var(--body-text)", "maxWidth": "620px", "lineHeight": "1.6"}),
        html.Button("+ Create a portfolio", id="pf-new-empty-btn", n_clicks=0, type="button",
                    style={**_PF_PRIMARY_BTN_STYLE, "marginTop": "8px"}),
    ])
    return html.Div(style={**_APP_CONTENT_STYLE, "paddingTop": "4px"}, children=[body, empty, _pf_trade_dialog()])


# --- Formatting --------------------------------------------------------------

def _pf_usd(v):
    return f"${v:,.0f}"


def _pf_signed_usd(v):
    if v is None or abs(v) < 0.5:
        return "—"
    return f"{'+' if v > 0 else '−'}${abs(v):,.0f}"


def _pf_signed_pct(v, digits=2):
    if v is None:
        return "—"
    if round(v, digits) == 0:
        return f"{0:.{digits}f}%"
    return f"{'+' if v > 0 else '−'}{abs(v):.{digits}f}%"


def _pf_tone(v):
    if v is None or round(v, 2) == 0:
        return "var(--body-text)"
    return "var(--up)" if v > 0 else "var(--down)"


def _pf_money_range(low, high):
    def short(x):
        if x is None:
            return "?"
        if x >= 1e6:
            return f"${x / 1e6:g}M"
        return f"${round(x / 1e3):g}K" if x >= 1e3 else f"${x:,.0f}"
    return f"{short(low)}–{short(high)}"


def _pf_short_name(title, limit=34):
    title = title or ""
    return title if len(title) <= limit else title[:limit - 1].rstrip() + "…"


_ticker_titles_cache = {"companies_id": None, "titles": {}}


def _pf_ticker_titles():
    """{TICKER: company title} from SEC's ticker map (first listing wins)."""
    companies = load_ticker_map(_session)
    if _ticker_titles_cache["companies_id"] != id(companies):
        titles = {}
        for c in companies:
            # Drop SEC's state-of-incorporation tag ("Occidental Petroleum Corp /De/").
            title = re.sub(r"\s*/[A-Za-z]{2,3}/?\s*$", "", c["title"])
            # Some SEC titles are all caps ("NVIDIA CORP") -- title-case those.
            titles.setdefault(c["ticker"].upper(), title.title() if title.isupper() else title)
        _ticker_titles_cache.update(companies_id=id(companies), titles=titles)
    return _ticker_titles_cache["titles"]


def _pf_find(portfolios, active_id):
    """The portfolio to show: the active one, else the first, else None."""
    portfolios = portfolios or []
    return next((p for p in portfolios if p["id"] == active_id), portfolios[0] if portfolios else None)


def _pf_new_portfolio(portfolios):
    """A fresh, empty portfolio named so it doesn't clash with `portfolios`."""
    names = {p["name"] for p in portfolios}
    name = next(n for n in (["My portfolio"] if not portfolios else []) +
                [f"Portfolio {i}" for i in range(len(portfolios) + 1, 100)] if n not in names)
    return {"id": f"p{int(time.time() * 1000):x}", "name": name, "cash": 0.0, "uc": False,
            "holdings": [], "watch": []}


def _pf_add_holding(portfolio, ticker):
    """Adds `ticker` to `portfolio` as a holding with no transactions yet
    (its row offers "Record your buy"), and takes it off the portfolio's
    own watchlist."""
    if all(h["t"] != ticker for h in portfolio["holdings"]):
        portfolio["holdings"].append({"t": ticker, "target": 0.0, "tx": []})
    portfolio["watch"] = [w for w in portfolio["watch"] if w != ticker]


def _pf_day(day):
    """`day` as "Nov 28, 2026"."""
    return f"{day:%b} {day.day}, {day.year}"


def _pf_sized_note(_portfolio, what, them="it"):
    return f"{what} added to Holdings — click Record your buy to enter the shares and price you paid."


def _pf_link(kind, key, idx, children, style=None, title=None):
    """A button that opens `key` in a tracker -- handled with the sidebar
    watchlist's rows by select_global_search_result/select_manager_candidate
    (same kind/key meanings; idx keeps ids unique across the page)."""
    btn = html.Button(children, id={"type": "pf-link", "kind": kind, "key": key, "idx": idx}, n_clicks=0,
                      type="button", className="pf-link", style={**_PF_LINK_BTN_STYLE, **(style or {})})
    if title:
        btn.title = title
    return btn


# --- Sidebar -----------------------------------------------------------------

def _render_portfolio_nav(portfolios, active_id, panel_open):
    if not portfolios:
        return html.Div("Track holdings, P&L and fund/Congress activity. Start one with +.",
                        style={"fontSize": "12px", "color": "var(--body-text)", "padding": "0 10px",
                               "lineHeight": "1.5"})
    shown = _pf_find(portfolios, active_id)
    rows = []
    for p in portfolios:
        on = panel_open and shown is not None and p["id"] == shown["id"]
        rows.append(html.Button(
            id={"type": "pf-nav", "id": p["id"]}, n_clicks=0, type="button", title=p["name"],
            className="pf-nav-row",
            style={**_sidebar_nav_row_style(on), "border": "none", "fontFamily": "inherit", "width": "100%",
                   "textAlign": "left"},
            children=[
                html.Span(style={**_sidebar_nav_dot_style(on), "borderRadius": "2px"}),
                html.Span(p["name"], style={"flex": "1", "minWidth": "0", "overflow": "hidden",
                                            "textOverflow": "ellipsis", "whiteSpace": "nowrap"}),
                html.Span(id={"type": "pf-nav-metric", "id": p["id"]}, style=_WATCHLIST_METRIC_STYLE),
            ],
        ))
    return rows


def _pf_nav_metric(portfolio, quotes):
    if not portfolio["holdings"]:
        return "empty"
    _rows, totals = portfolio_data.position_rows(portfolio, quotes)
    if not totals["holdings_value"] or totals["day_pct"] is None:
        return "—"
    return html.Span(_pf_signed_pct(totals["day_pct"]), style={"color": _pf_tone(totals["day_pct"])})


def _pf_shares(v):
    """A share count: whole numbers plain, fractions to 4 places."""
    if v is None:
        return "—"
    return f"{v:,.0f}" if abs(v - round(v)) < 5e-5 else f"{v:,.4f}".rstrip("0").rstrip(".")


def _pf_price(v):
    return f"${v:,.2f}" if v else "—"


def _pf_cents(v):
    return f"${v:,.2f}"


# --- Panel sections ----------------------------------------------------------

def _pf_stat_tiles(totals):
    def tile(label, value, sub, value_color="var(--text)", sub_color="var(--body-text)", title=None):
        return html.Div(style=_KPI_TILE_STYLE, title=title, children=[
            html.Span(label, style=_KPI_TILE_LABEL_STYLE),
            html.Span(value, style={**_KPI_TILE_VALUE_STYLE, "color": value_color}),
            html.Span(sub, style={**_KPI_TILE_SUB_STYLE, "color": sub_color}),
        ])

    n = totals["open"]
    has_trades = bool(totals["bought"])
    ret = totals["total_return"] if has_trades else None
    parts = [f"{_pf_signed_usd(totals['unrealized'])} unrealized"] if totals["unrealized"] else []
    if abs(totals["realized"]) >= 0.5:
        parts.append(f"{_pf_signed_usd(totals['realized'])} realized")
    cash_sub = (f"{totals['cash_weight']:.1f}% of value" if totals["cash"] else "none recorded")
    return [
        tile("Value", _pf_usd(totals["value"]),
             f"{n} position{'s' if n != 1 else ''}" + (" + cash" if totals["cash"] else "")),
        tile("Today", _pf_signed_usd(totals["day_usd"]) if totals["holdings_value"] else "—",
             _pf_signed_pct(totals["day_pct"]) if totals["holdings_value"] else " ",
             _pf_tone(totals["day_usd"]), _pf_tone(totals["day_usd"])),
        tile("Total return", _pf_signed_usd(ret) if ret is not None else "—",
             " · ".join(parts) or ("price gains + dividends" if has_trades else "record a buy to start"),
             _pf_tone(ret), title="Unrealized gains on what you hold, plus realized gains on what you sold, "
                                  "plus dividends received"),
        tile("Dividend income", f"{_pf_usd(totals['income'])}/yr",
             (f"{totals['income_yield']:.2f}% yield · " if totals["income"] and totals["income_yield"] else "")
             + (f"{_pf_usd(totals['div_12m'])} received past 12 mo" if totals["dividends"]
                else "none received yet"),
             title="Projected: the past 12 months' dividends per share on the shares you hold now. "
                   "Yield is that over today's value. See the Dividends tab for what you've received."),
        tile("Cash", _pf_usd(totals["cash"]), cash_sub),
    ]


_PF_CASH_COLOR = "var(--body-text)"


def _pf_allocation(rows, totals):
    open_rows = [(i, r) for i, r in enumerate(rows) if r["status"] == "open" and r["weight"] > 0]
    segs = [(r["t"], _PF_COLORS[i % len(_PF_COLORS)], r["weight"], r["target"]) for i, r in open_rows]
    if totals["cash_weight"] > 0:
        segs.append(("Cash", _PF_CASH_COLOR, totals["cash_weight"], 0.0))
    bar = [html.Div(title=f"{t} {w:.1f}%" + (f" · target {g:g}%" if g else ""),
                    className="pf-alloc-cash" if t == "Cash" else None,
                    style={"height": "12px", "backgroundColor": c, "width": f"{w:.3f}%"})
           for t, c, w, g in segs]
    legend = []
    for t, c, w, g in segs:
        drift = w - g if g else None
        legend.append(html.Div(style={"display": "flex", "alignItems": "center", "gap": "6px", "fontSize": "12px"},
                               children=[
            html.Span(className="pf-alloc-cash" if t == "Cash" else None,
                      style={"width": "8px", "height": "8px", "borderRadius": "2px", "backgroundColor": c}),
            html.Span(t, style={"fontFamily": _MONO if t != "Cash" else "inherit", "color": "var(--text)"}),
            html.Span(f"{w:.1f}%", style={"fontFamily": _MONO, "color": "var(--body-text)"}),
        ] + ([html.Span(f"→ {g:g}%", title=f"Target {g:g}% ({'+' if drift > 0 else '−'}{abs(drift):.1f} pts)",
                        style={"fontFamily": _MONO, "fontSize": "11px",
                               "color": "var(--down)" if abs(drift) >= 5 else "var(--body-text)"})]
             if g else [])))
    targeted = [(t, w - g) for t, _c, w, g in segs if g]
    if not segs:
        note, color = "Record a buy to see your allocation", "var(--body-text)"
    elif targeted:
        t, drift = max(targeted, key=lambda x: abs(x[1]))
        note = (f"Largest drift: {t} {'+' if drift > 0 else '−'}{abs(drift):.1f} pts vs target"
                if abs(drift) >= 0.05 else "On target")
        color = "var(--down)" if abs(drift) >= 5 else "var(--body-text)"
    else:
        note, color = "Share of today's value, cash included · set targets in each holding's details", \
            "var(--body-text)"
    return bar, legend, note, {"fontSize": "12px", "color": color}


# Fixed colors per sector, so Technology is the same color in every view and
# portfolio. Groups that aren't sectors get neutral tones.
_PF_SECTOR_ORDER = ["Technology", "Financial Services", "Healthcare", "Consumer Cyclical", "Communication Services",
                    "Industrials", "Consumer Defensive", "Energy", "Utilities", "Real Estate", "Basic Materials"]
_PF_NEUTRAL = {portfolio_data.CASH: _PF_CASH_COLOR, portfolio_data.FUNDS: "oklch(0.6 0.03 250)",
               "Bonds": "oklch(0.62 0.05 200)", "Other": "oklch(0.5 0.01 250)",
               portfolio_data.UNKNOWN: "oklch(0.5 0.01 250)"}
_PF_VIEW_LIMIT = 8


def _pf_seg_color(label, i):
    if label in _PF_NEUTRAL:
        return _PF_NEUTRAL[label]
    if label in _PF_SECTOR_ORDER:
        return _PF_COLORS[_PF_SECTOR_ORDER.index(label) % len(_PF_COLORS)]
    return _PF_COLORS[i % len(_PF_COLORS)]


def _pf_capped(segs, limit=_PF_VIEW_LIMIT):
    """The largest `limit` slices, the rest folded into "Other"."""
    if len(segs) <= limit:
        return list(segs)
    head, rest = list(segs[:limit - 1]), segs[limit - 1:]
    return head + [("Other", sum(w for _k, w in rest))]


def _pf_stack_bar(segs):
    return html.Div(style=_PF_ALLOC_BAR_STYLE, children=[
        html.Div(title=f"{k} {w:.1f}%", className="pf-alloc-cash" if k == portfolio_data.CASH else None,
                 style={"height": "12px", "backgroundColor": _pf_seg_color(k, i), "width": f"{w:.3f}%"})
        for i, (k, w) in enumerate(segs)])


def _pf_swatch(color, cash=False):
    return html.Span(className="pf-alloc-cash" if cash else None,
                     style={"width": "8px", "height": "8px", "borderRadius": "2px", "flex": "none",
                            "backgroundColor": color})


def _pf_view_chips(segs, note=None):
    """A view as a bar and a legend of chips (industry, type)."""
    segs = _pf_capped(segs)
    legend = html.Div(style={"display": "flex", "flexWrap": "wrap", "gap": "8px 18px"}, children=[
        html.Div(style={"display": "flex", "alignItems": "center", "gap": "6px", "fontSize": "12px"}, children=[
            _pf_swatch(_pf_seg_color(k, i), k == portfolio_data.CASH),
            html.Span(k, style={"color": "var(--text)"}),
            html.Span(f"{w:.1f}%", style={"fontFamily": _MONO, "color": "var(--body-text)"}),
        ]) for i, (k, w) in enumerate(segs)])
    out = [_pf_stack_bar(segs), legend]
    if note:
        out.append(html.Span(note, style={"fontSize": "12px", "color": "var(--body-text)"}))
    return out


def _pf_view_sectors(segs, bench, note=None):
    """A view as a bar, then one row per slice with the S&P 500's weight
    for that sector marked on the bar (sector, inside ETFs)."""
    segs = _pf_capped(segs, 12)
    top = max([w for _k, w in segs] + [v * 100 for v in bench.values()] + [1e-9])
    rows = []
    for i, (k, w) in enumerate(segs):
        ref = bench.get(k)
        rows.append(html.Div(className="pf-sector-row", children=[
            html.Div(style={"display": "flex", "alignItems": "center", "gap": "8px", "minWidth": "0"}, children=[
                _pf_swatch(_pf_seg_color(k, i), k == portfolio_data.CASH),
                html.Span(k, style={"color": "var(--text)", "whiteSpace": "nowrap", "overflow": "hidden",
                                    "textOverflow": "ellipsis"}),
            ]),
            html.Div(className="pf-sector-track", children=[
                html.Div(className="pf-sector-fill", style={"width": f"{w / top * 100:.1f}%",
                                                            "backgroundColor": _pf_seg_color(k, i)}),
            ] + ([html.Div(className="pf-sector-ref", title=f"S&P 500: {ref * 100:.1f}%",
                           style={"left": f"{ref * 100 / top * 100:.1f}%"})] if ref is not None else [])),
            html.Span(f"{w:.1f}%", style={**_PF_NUM_STYLE, "color": "var(--text)"}),
            html.Span(f"{ref * 100:.0f}%" if ref is not None else "", style={**_PF_NUM_STYLE,
                                                                            "color": "var(--body-text)"}),
        ]))
    head = html.Div(className="pf-sector-row pf-sector-head", children=[
        html.Span(""), html.Span(""),
        html.Span("You", style={"textAlign": "right"}),
        html.Span("S&P 500", style={"textAlign": "right"},
                  title="Each sector's share of the S&P 500 (from SPY). The tick on each bar marks it."),
    ])
    out = [_pf_stack_bar(segs), html.Div([head] + rows)]
    if note:
        out.append(html.Span(note, style={"fontSize": "12px", "color": "var(--body-text)"}))
    return out


def _pf_companies(companies, titles):
    """What you really own: the largest companies counting each fund's top
    holdings, with how much comes from where."""
    top = companies["top"]
    if not top:
        return []
    rows = []
    for e in top:
        parts = ([f"{e['direct']:.1f}% direct"] if e["direct"] else []) + \
                [f"{w:.1f}% via {f}" for f, w in e["via"][:3]]
        rows.append(html.Div(className="pf-company-row", children=[
            html.Span(e["t"], style={"fontFamily": _MONO, "fontWeight": "500", "color": "var(--text)"}),
            html.Span(_pf_short_name(titles.get(e["t"]) or e["name"] or "", 30),
                      style={"color": "var(--body-text)", "whiteSpace": "nowrap", "overflow": "hidden",
                             "textOverflow": "ellipsis"}),
            html.Span(" + ".join(parts), style={"fontFamily": _MONO, "fontSize": "11px", "color": "var(--body-text)",
                                                "whiteSpace": "nowrap", "overflow": "hidden",
                                                "textOverflow": "ellipsis"}),
            html.Span(f"{e['weight']:.1f}%", style={**_PF_NUM_STYLE, "color": "var(--text)"}),
        ]))
    cov = companies["coverage"]
    return [html.Div(style={"display": "flex", "justifyContent": "space-between", "gap": "12px", "flexWrap": "wrap",
                            "marginTop": "6px"}, children=[
                html.Span("Largest companies you own", style=_PF_LABEL_STYLE),
                html.Span(f"From each fund's top 10 holdings ({cov * 100:.0f}% of what your funds hold)"
                          if cov is not None else "", style={"fontSize": "11px", "color": "var(--body-text)"}),
            ]),
            html.Div(rows)]


def _pf_alloc_views(views, bench, titles):
    """Children for the Sector / Industry / Type / Inside ETFs views."""
    empty = html.Div("Record a buy to see your allocation.", style={"fontSize": "12px",
                                                                    "color": "var(--body-text)"})
    if not views["type"]:
        return empty, empty, empty, empty
    funds_note = ("ETFs and funds are one slice here — see Inside ETFs for what they hold."
                  if any(k == portfolio_data.FUNDS for k, _w in views["type"]) else None)
    sector = _pf_view_sectors(views["sector"], bench, funds_note)
    industry = _pf_view_chips(views["industry"], funds_note)
    kind = _pf_view_chips(views["type"])
    if views["inside"] is None:
        inside = html.Div("No ETFs or funds in this portfolio.", style={"fontSize": "12px",
                                                                         "color": "var(--body-text)"})
    else:
        inside = _pf_view_sectors(views["inside"], bench,
                                  "Each fund split by the sectors it holds, plus the bonds and cash inside it.") + \
            _pf_companies(views["companies"], titles)
    return sector, industry, kind, inside


_PF_RISK_COLORS = {"high": "var(--down)", "watch": "oklch(0.78 0.13 75)", "info": "var(--body-text)"}


def _pf_risk_notes(notes, rows):
    if not notes:
        held = [r for r in rows if r["status"] == "open" and r["weight"] > 0]
        if not held:
            return html.Div("Record a buy to see notes on how concentrated your portfolio is.",
                            style={"fontSize": "13px", "color": "var(--body-text)"})
        big = max(held, key=lambda r: r["weight"])
        return html.Div(f"Nothing stands out. Your largest position is {big['t']} at {big['weight']:.0f}%.",
                        style={"fontSize": "13px", "color": "var(--body-text)"})
    return html.Ul(className="pf-risk-list", children=[
        html.Li(className=f"pf-risk {n['level']}", children=[
            html.Span(className="pf-risk-dot", style={"backgroundColor": _PF_RISK_COLORS[n["level"]]}),
            html.Span(n["text"]),
        ]) for n in notes])


_PF_CALENDAR_LIMIT = 8


def _pf_calendar(events, today=None):
    today = today or date.today()
    if not events:
        return html.Div("No earnings or ex-dividend dates for your holdings in the next 90 days.",
                        style={"padding": "16px 20px", "fontSize": "13px", "color": "var(--body-text)"})
    out = []
    for e in events[:_PF_CALENDAR_LIMIT]:
        days = (e["d"] - today).days
        when = "Today" if days == 0 else "Tomorrow" if days == 1 else f"{e['d']:%a} {e['d']:%b} {e['d'].day}"
        if e["kind"] == "earnings":
            what = "Earnings" + (f" · {e['timing']}" if e["timing"] else "")
        else:
            what = "Ex-dividend" + (f" · ≈{_pf_cents(e['amount'])}" if e.get("amount") else "")
        tip = ("Estimated from the company's usual schedule" if e["kind"] == "earnings"
               else "Estimated from the usual gap between its dividends") if e["estimated"] else None
        out.append(html.Div(className="pf-cal-row", children=[
            html.Span(when, style={"fontFamily": _MONO, "fontSize": "12px",
                                   "color": "var(--text)" if days <= 7 else "var(--body-text)"}),
            html.Span(e["t"], style={"fontFamily": _MONO, "fontWeight": "500", "color": "var(--text)"}),
            html.Span([what] + ([html.Span("est.", className="pf-est", title=tip)] if e["estimated"] else []),
                      title=(f"{_pf_cents(e['per_share'])} per share" if e["kind"] == "exdiv" and e.get("per_share")
                             else None),
                      style={"fontSize": "12px", "color": "var(--body-text)", "display": "flex", "gap": "6px",
                             "alignItems": "center", "justifyContent": "flex-end"}),
        ]))
    if len(events) > _PF_CALENDAR_LIMIT:
        out.append(html.Div(f"+{len(events) - _PF_CALENDAR_LIMIT} more in the next 90 days",
                            style={"padding": "10px 20px", "fontSize": "12px", "color": "var(--body-text)"}))
    return out


def _pf_fact(label, value, sub=None, title=None, extra=None):
    return html.Div(className="pf-fact", title=title, children=[
        html.Span(label, style=_PF_LABEL_STYLE),
        html.Span(value if value not in (None, "") else "—",
                  style={"fontFamily": _MONO, "fontSize": "14px", "color": "var(--text)"}),
        *([extra] if extra is not None else []),
        *([html.Span(sub, style={"fontSize": "11px", "color": "var(--body-text)"})] if sub else []),
    ])


def _pf_range_fact(low, high, price):
    """52-week range: a track from low to high with today's price on it."""
    if not (low and high and price and high > low):
        return _pf_fact("52-week range", None)
    pos = min(max((price - low) / (high - low), 0.0), 1.0)
    off_high = (price / high - 1) * 100
    return _pf_fact("52-week range", f"{_pf_price(low)} – {_pf_price(high)}",
                    sub="At the 52-week high" if off_high > -0.5 else f"{abs(off_high):.0f}% below the high",
                    extra=html.Div(className="pf-range-track", children=html.Div(
                        className="pf-range-dot", style={"left": f"{pos * 100:.1f}%"},
                        title=f"Today {_pf_price(price)}")))


def _pf_split_bar(split):
    parts = [("Buy", split.get("pct_buy"), "var(--up)"), ("Hold", split.get("pct_hold"), "var(--body-text)"),
             ("Sell", split.get("pct_sell"), "var(--down)")]
    if parts[0][1] is None:
        return None
    return html.Div(style={"display": "flex", "flexDirection": "column", "gap": "4px"}, children=[
        html.Div(className="pf-split-bar", children=[
            html.Div(style={"width": f"{(v or 0) * 100:.1f}%", "backgroundColor": c}) for _l, v, c in parts]),
        html.Span(" · ".join(f"{l} {(v or 0) * 100:.0f}%" for l, v, _c in parts)
                  + (f" · {int(split['rating_count'])} analysts" if split.get("rating_count") else ""),
                  style={"fontSize": "11px", "color": "var(--body-text)", "fontFamily": _MONO}),
    ])


def _pf_insight_section(title, children):
    return html.Div(className="pf-insight-section", children=[html.Span(title, style=_PF_LABEL_STYLE), *children])


def _pf_insight(t, prof, price, split, earnings, funds, fund_total, trades, titles):
    """A holding's details, shown above its transactions when the row is
    open: price and valuation facts, then analysts, earnings and who else
    holds or trades it. ETFs get fund facts and top holdings instead."""
    muted = {"fontSize": "12px", "color": "var(--body-text)"}
    if not prof:
        return html.Div("Details aren't available for this ticker right now.", style=muted)
    fund = portfolio_data.is_fund(prof)
    facts = [_pf_range_fact(prof.get("low52"), prof.get("high52"), price)]
    if fund:
        facts += [
            _pf_fact("Expense ratio", f"{prof['expense_ratio']:.2f}%" if prof.get("expense_ratio") is not None
                     else None),
            _pf_fact("Yield", f"{prof['div_yield']:.2f}%" if prof.get("div_yield") else None),
            _pf_fact("Fund size", _fmt_big_dollars(prof.get("total_assets")),
                     sub=" · ".join(x for x in (prof.get("category"), prof.get("fund_family")) if x) or None),
        ]
    else:
        pe, fpe = prof.get("trailing_pe"), prof.get("forward_pe")
        facts += [
            _pf_fact("P/E", f"{pe:.1f}" if pe else None, sub=f"{fpe:.1f} forward" if fpe else None,
                     title="Price over the last 12 months' earnings per share; forward uses next year's estimate"),
            _pf_fact("Dividend yield", f"{prof['div_yield']:.2f}%" if prof.get("div_yield") else "None",
                     sub=f"Last ex-dividend {_pf_day(prof['ex_div'])}" if prof.get("ex_div") else None),
            _pf_fact("Market cap", _fmt_big_dollars(prof.get("market_cap")),
                     sub=prof.get("industry")),
            _pf_fact("Short interest",
                     f"{prof['short_pct_float'] * 100:.1f}% of float" if prof.get("short_pct_float") is not None
                     else None,
                     sub=" · ".join(x for x in (
                         f"{prof['short_ratio']:.1f} days to cover" if prof.get("short_ratio") else None,
                         f"as of {prof['short_date']:%b} {prof['short_date'].day}" if prof.get("short_date") else None)
                         if x) or None,
                     title="Shares sold short, reported twice a month. Days to cover: shares short over average "
                           "daily volume."),
        ]
    sections = []
    if fund:
        hold = ((prof.get("fund") or {}).get("holdings") or [])[:6]
        sections.append(_pf_insight_section("Top holdings", [
            html.Div(className="pf-mini-row", children=[
                html.Span(sym, style={"fontFamily": _MONO, "color": "var(--text)", "width": "52px", "flex": "none"}),
                html.Span(_pf_short_name(name, 26), style={"flex": "1", "minWidth": "0", "overflow": "hidden",
                                                            "textOverflow": "ellipsis", "whiteSpace": "nowrap"}),
                html.Span(f"{w * 100:.1f}%", style={"fontFamily": _MONO}),
            ]) for sym, name, w in hold] or [html.Span("Not available.", style=muted)]))
        secs = sorted(((prof.get("fund") or {}).get("sectors") or {}).items(), key=lambda kv: -kv[1])[:5]
        sections.append(_pf_insight_section("Sectors", [
            html.Div(className="pf-mini-row", children=[
                html.Span(k, style={"flex": "1"}), html.Span(f"{v * 100:.0f}%", style={"fontFamily": _MONO})])
            for k, v in secs] or [html.Span("Not available (e.g. a bond fund).", style=muted)]))
    else:
        target = prof.get("target_mean")
        analyst = []
        if target and price:
            up = (target / price - 1) * 100
            analyst.append(html.Div(style={"display": "flex", "alignItems": "baseline", "gap": "8px",
                                           "flexWrap": "wrap"}, children=[
                html.Span(_pf_price(target), style={"fontFamily": _MONO, "fontSize": "14px", "color": "var(--text)"}),
                html.Span(f"{'+' if up >= 0 else '−'}{abs(up):.{0 if abs(up) >= 10 else 1}f}% from today",
                          style={"fontFamily": _MONO, "fontSize": "12px", "color": _pf_tone(up)}),
            ]))
            if prof.get("target_low") and prof.get("target_high"):
                analyst.append(html.Span(f"Range {_pf_price(prof['target_low'])} – {_pf_price(prof['target_high'])}",
                                         style=muted))
        bar = _pf_split_bar(split or {})
        if bar is not None:
            analyst.append(bar)
        sections.append(_pf_insight_section("Analyst target", analyst or [html.Span("No analyst coverage.",
                                                                                     style=muted)]))
        earn = []
        nxt = prof.get("next_earnings")
        if nxt is not None:
            d = nxt.astimezone(portfolio_data._NY).date()
            timing = portfolio_data.earnings_timing(nxt)
            earn.append(html.Div(style={"display": "flex", "gap": "6px", "alignItems": "center"}, children=[
                html.Span(f"Next {d:%a} {d:%b} {d.day}" + (f", {timing}" if timing else ""),
                          style={"fontSize": "13px", "color": "var(--text)"}),
            ] + ([html.Span("est.", className="pf-est", title="Estimated from the company's usual schedule")]
                 if prof.get("earnings_estimated") else [])))
        reported = [e for e in (earnings or []) if e["actual"] is not None][-4:]
        for e in reversed(reported):
            est, act = e["estimate"], e["actual"]
            if est:
                surprise = (act - est) / abs(est) * 100
                verdict, color = ("Beat", "var(--up)") if act > est else ("Missed", "var(--down)") if act < est \
                    else ("Met", "var(--body-text)")
                how = f"{verdict} by {abs(surprise):.0f}%" if verdict != "Met" else "Met"
            else:
                how, color = "", "var(--body-text)"
            earn.append(html.Div(className="pf-mini-row", children=[
                html.Span(f"{e['date']:%b} {e['date'].day} '{e['date']:%y}",
                          style={"fontFamily": _MONO, "width": "78px", "flex": "none", "whiteSpace": "nowrap"}),
                html.Span(f"EPS ${act:.2f}" + (f" vs ${est:.2f}" if est is not None else ""),
                          style={"fontFamily": _MONO, "flex": "1"}),
                html.Span(how, style={"fontFamily": _MONO, "color": color}),
            ]))
        sections.append(_pf_insight_section("Earnings", earn or [html.Span("No earnings data.", style=muted)]))
    who = []
    if funds:
        who.append(html.Span(f"Held by {fund_total} tracked fund{'s' if fund_total != 1 else ''}", style=muted))
        for i, (cik, name, w) in enumerate(funds[:3]):
            who.append(html.Div(className="pf-mini-row", children=[
                _pf_link("manager", cik, f"i{t}{i}", _short_manager_name(name),
                         style={"fontFamily": "inherit", "fontWeight": "400", "color": "var(--text)", "flex": "1",
                                "textAlign": "left", "minWidth": "0", "overflow": "hidden",
                                "textOverflow": "ellipsis", "whiteSpace": "nowrap"},
                         title="Open in Managers"),
                html.Span(f"{w:.1f}% of fund", style={"fontFamily": _MONO}),
            ]))
    # One line per member and direction, newest first (trades come newest
    # first), repeat trades added up -- as in the Activity card.
    grouped = {}
    for tr in trades:
        g = grouped.setdefault((tr["member_key"], tr["side"]), {**tr, "n": 0, "low": 0, "high": 0})
        g["n"] += 1
        g["low"] += tr["low"] or 0
        g["high"] += tr["high"] or 0
    groups = list(grouped.values())
    for i, g in enumerate(groups[:3]):
        who.append(html.Div(className="pf-mini-row", children=[
            _pf_link("politician", g["member_key"], f"c{t}{i}", g["member"],
                     style={"fontFamily": "inherit", "fontWeight": "400", "color": "var(--text)", "flex": "1",
                            "textAlign": "left", "minWidth": "0", "overflow": "hidden", "textOverflow": "ellipsis",
                            "whiteSpace": "nowrap"},
                     title="Open in Politicians"),
            html.Span(f"{'Bought' if g['side'] == 'buy' else 'Sold'} {_pf_money_range(g['low'], g['high'])}"
                      + (f" ×{g['n']}" if g["n"] > 1 else ""),
                      title=f"{g['n']} trades in the last 90 days" if g["n"] > 1 else None,
                      style={"fontFamily": _MONO, "color": "var(--up)" if g["side"] == "buy" else "var(--down)"}),
            html.Span(f"{g['date']:%b} {g['date'].day}", style={"fontFamily": _MONO, "width": "48px",
                                                                "textAlign": "right"}),
        ]))
    if len(groups) > 3:
        more = sum(g["n"] for g in groups[3:])
        who.append(html.Span(f"+{more} more Congress trade{'s' if more != 1 else ''} in 90 days", style=muted))
    # 13F holdings resolve to stocks, so for a fund an empty section says
    # nothing useful -- left out.
    if who or not fund:
        sections.append(_pf_insight_section("Funds & Congress", who or [
            html.Span("No tracked fund holds it, and no Congress trades in 90 days.", style=muted)]))
    return html.Div(className="pf-insight", children=[
        html.Div(className="pf-facts", children=facts),
        html.Div(className="pf-insight-grid", children=sections),
        html.Div(style={"display": "flex", "justifyContent": "flex-end"}, children=_pf_link(
            "company", t, f"i{t}", f"Open {t} in Companies →", title=f"Open {t} in Companies",
            style={"fontFamily": "inherit", "fontSize": "12px", "fontWeight": "400", "color": "var(--body-text)"})),
    ])


def _pf_head(cells, grid):
    return html.Div(style={**_PF_TABLE_HEAD_STYLE, "gridTemplateColumns": grid}, children=[
        html.Span(c, style={"textAlign": "right"} if right else None, title=title)
        for c, right, title in cells])


def _pf_two_line(top, bottom, color):
    """A right-aligned figure with a smaller one under it (e.g. $ and %)."""
    return html.Div(style={"display": "flex", "flexDirection": "column", "alignItems": "flex-end", "gap": "1px"},
                    children=[html.Span(top, style={**_PF_NUM_STYLE, "color": color}),
                              html.Span(bottom, style={**_PF_NUM_STYLE, "fontSize": "11px", "color": color})])


def _pf_return_cell(r):
    tip = [f"Unrealized {_pf_signed_cents(r['unrealized'])}"] if r["status"] == "open" else []
    tip += [f"Realized {_pf_signed_cents(r['realized'])}", f"Dividends {_pf_cents(r['dividends'])}"]
    cell = _pf_two_line(_pf_signed_usd(r["total_return"]), _pf_signed_pct(r["return_pct"], 1),
                        _pf_tone(r["total_return"]))
    cell.title = " · ".join(tip) + (" (undated buys aren't counted for dividends)" if r["undated"] else "")
    return cell


def _pf_signed_cents(v):
    return "$0.00" if abs(v) < 0.005 else f"{'+' if v > 0 else '−'}${abs(v):,.2f}"


def _pf_security_cell(t, i, titles, color, v, expandable=True, sub=None, opened=False):
    """Chevron (expands the row's transactions), swatch, ticker link, name."""
    chev = (html.Button("›", id={"type": "pf-expand", "t": t, "v": v}, n_clicks=0, type="button",
                        className="pf-chev open" if opened else "pf-chev", title=f"Show {t}'s details",
                        **{"aria-label": f"Show {t}'s transactions"})
            if expandable else html.Span(className="pf-chev-spacer"))
    name = html.Span(_pf_short_name(titles.get(t, "")), style={"color": "var(--body-text)", "whiteSpace": "nowrap",
                                                                "overflow": "hidden", "textOverflow": "ellipsis"})
    if sub:
        name = html.Div(style={"display": "flex", "flexDirection": "column", "minWidth": "0"}, children=[
            name, html.Span(sub, style={"fontSize": "11px", "color": "var(--body-text)"})])
    return html.Div(style={"display": "flex", "gap": "8px", "alignItems": "center", "minWidth": "0"}, children=[
        chev,
        html.Span(style={"width": "8px", "height": "8px", "borderRadius": "2px", "flex": "none",
                         "backgroundColor": color}),
        _pf_link("company", t, f"{v}{i}", t, style={"width": "50px", "flex": "none"}, title=f"Open {t} in Companies"),
        name,
    ])


def _pf_tx_kind_badge(k):
    return html.Span("Buy" if k == "b" else "Sell", className=f"pf-badge {'buy' if k == 'b' else 'sell'}")


def _pf_tx_actions(t, lot, v):
    what = (f"{'buy' if lot['k'] == 'b' else 'sale'} of {_pf_shares(lot['sh'])} {t}"
            + (f" on {_pf_day(lot['d'])}" if lot["d"] else ""))
    return html.Div(className="pf-row-actions", style={"display": "flex", "gap": "10px", "justifyContent": "flex-end"},
                    children=[
        html.Button("✎", id={"type": "pf-tx-edit", "t": t, "id": lot["id"], "v": v}, n_clicks=0, type="button",
                    title=f"Edit this {what}", className="pf-icon-btn", **{"aria-label": f"Edit this {what}"},
                    style=_PF_ICON_BTN_STYLE),
        dcc.ConfirmDialogProvider(
            id={"type": "pf-tx-del", "t": t, "id": lot["id"], "v": v},
            message=f"Delete this {what}? Cash isn't changed.",
            children=html.Button("×", type="button", title=f"Delete this {what}", className="pf-remove-btn",
                                 **{"aria-label": f"Delete this {what}"}, style=_PF_ICON_BTN_STYLE)),
    ])


def _pf_lot_text(lot):
    return html.Span([_pf_shares(lot["sh"]), html.Span(" sh @ ", style={"color": "var(--body-text)"}),
                      _pf_cents(lot["px"])], style={"fontFamily": _MONO})


def _pf_detail(r, v, insight=None, opened=False):
    """A row's expansion: its transactions oldest first, then dividends,
    realized gain, its target weight and removing it. Hidden until the
    row's chevron is clicked (see apply_portfolio_expanded)."""
    t = r["t"]
    lot_rows = []
    for lot in r["lots"]:
        realized = lot.get("realized")
        lot_rows.append(html.Div(className="pf-row pf-lot", style={
            "display": "grid", "gridTemplateColumns": _PF_LOT_GRID, "gap": "12px", "alignItems": "center",
            "padding": "7px 20px 7px 50px", "fontSize": "12px"}, children=[
            _pf_tx_kind_badge(lot["k"]),
            html.Span(_pf_day(lot["d"]) if lot["d"] else "Date unknown",
                      className=None if lot["d"] else "pf-missing",
                      title=None if lot["d"] else "Edit it to add the date — needed for the chart and dividends",
                      style={"fontFamily": _MONO}),
            _pf_lot_text(lot),
            html.Span(_pf_cents(lot["amount"]), style={**_PF_NUM_STYLE, "fontSize": "12px"}),
            html.Span(f"realized {_pf_signed_cents(realized)}" if realized is not None else "",
                      style={**_PF_NUM_STYLE, "fontSize": "12px", "color": _pf_tone(realized)}),
            _pf_tx_actions(t, lot, v),
        ]))
    facts = []
    if r["dividends"]:
        facts.append(f"Dividends {_pf_cents(r['dividends'])}")
    if r["lots"] and any(l["k"] == "s" for l in r["lots"]):
        facts.append(f"Realized {_pf_signed_cents(r['realized'])}")
    footer = [html.Span(" · ".join(facts), style={"fontFamily": _MONO, "color": "var(--body-text)"})]
    if r["status"] == "open":
        footer.append(html.Label(style={"display": "flex", "alignItems": "center", "gap": "6px",
                                        "color": "var(--body-text)"}, children=[
            "Target",
            html.Div(className="pf-input-box pf-compact", style={**_PF_INPUT_BOX_STYLE, "padding": "0 8px",
                                                                 "width": "74px", "height": "30px"},
                     children=[dcc.Input(id={"type": "pf-target", "t": t}, type="number", min=0, max=100, step="any",
                                         debounce=True, className="pf-bare-input", placeholder="—",
                                         value=round(r["target"], 2) if r["target"] else None,
                                         style=_PF_BARE_INPUT_STYLE),
                               html.Span("%", style={"fontFamily": _MONO})]),
            html.Span("of portfolio", style={"fontSize": "11px"}),
        ], title="The weight you're aiming for — the allocation bar shows how far off you are"))
    footer.append(dcc.ConfirmDialogProvider(
        id={"type": "pf-remove", "t": t, "v": v},
        message=f"Remove {t} and all {len(r['lots'])} of its transactions from this portfolio? Cash isn't changed.",
        children=html.Button(f"Remove {t}", type="button", className="pf-remove-btn pf-text-btn",
                             style={**_PF_ICON_BTN_STYLE, "fontSize": "12px"})))
    # The holding's details, above its transactions: fetched only once the
    # row is opened (render_portfolio_insight), then built in with the
    # table while it stays open (render_portfolio), so an edit doesn't
    # blank them. "filled" marks the ones that have them.
    insight = ([html.Div(id={"type": "pf-insight", "t": t, "v": v},
                         className="pf-insight-wrap" + (" filled" if insight is not None else ""),
                         children=insight if insight is not None else _pf_loading_text(),
                         style={"padding": "12px 20px 4px 50px"})] if v == "o" else [])
    return html.Div(id={"type": "pf-detail", "t": t, "v": v}, className="pf-detail",
                    style={"display": "block"} if opened else _PF_HIDDEN, children=[
        *insight,
        *([html.Div("Transactions", className="pf-detail-label")] if insight else []),
        *lot_rows,
        html.Div(style={"display": "flex", "gap": "10px 22px", "alignItems": "center", "flexWrap": "wrap",
                        "justifyContent": "flex-end", "padding": "8px 20px 12px 50px", "fontSize": "12px"},
                 children=[html.Div(footer[0], style={"marginRight": "auto"}), *footer[1:]]),
    ])


def _pf_trade_buttons(t, can_sell=True):
    btn = {**_PF_SECONDARY_BTN_STYLE, "padding": "4px 9px"}
    return html.Div(className="pf-row-actions", style={"display": "flex", "gap": "6px", "justifyContent": "flex-end"},
                    children=[
        html.Button("Buy", id={"type": "pf-tx-open", "t": t, "k": "b", "v": "o"}, n_clicks=0, type="button",
                    className="pf-header-btn", title=f"Record a buy of {t}", style=btn),
    ] + ([html.Button("Sell", id={"type": "pf-tx-open", "t": t, "k": "s", "v": "o"}, n_clicks=0, type="button",
                      className="pf-header-btn", title=f"Record a sale of {t}", style=btn)] if can_sell else []))


def _pf_open_table(rows, totals, titles, insights=None):
    """The Open tab. `insights` ({ticker: details}) are the rows that are
    expanded: drawn open, with their details, so an edit re-renders them
    as they were in one pass."""
    insights = insights or {}
    head = _pf_head([("Security", False, None), ("Shares", True, None),
                     ("Avg cost", True, "What you paid per share, on average, for the shares you still hold"),
                     ("Price", True, None), ("Value", True, None),
                     ("Weight", False, "Share of the portfolio's value, cash included"),
                     ("Day", True, None),
                     ("Return", True, "Unrealized + realized gains + dividends, and as a % of everything you "
                                      "paid for it"),
                     ("", False, None)], _PF_OPEN_GRID)
    shown = [(i, r) for i, r in enumerate(rows) if r["status"] in ("open", "empty")]
    if not shown and not totals["cash"]:
        return [head, html.Div("No holdings yet. Search for a stock below to record your first buy, use Buy… on "
                               "the watchlist, or + Add to list on any stock in Companies.",
                               style={"padding": "18px 20px", "fontSize": "13px", "color": "var(--body-text)",
                                      "borderBottom": _PF_ROW_LINE})] + [_pf_cash_row(totals)]
    max_weight = max([r["weight"] for _i, r in shown] + [totals["cash_weight"], 1e-9])
    out = [head]
    for i, r in shown:
        t, color = r["t"], _PF_COLORS[i % len(_PF_COLORS)]
        if r["status"] == "empty":
            out.append(html.Div(className="pf-row", style={**_PF_ROW_STYLE, "gridTemplateColumns": _PF_OPEN_GRID},
                                children=[
                _pf_security_cell(t, i, titles, color, "o", expandable=False),
                html.Div(style={"gridColumn": "2 / span 7", "display": "flex", "alignItems": "center", "gap": "10px",
                                "fontSize": "12px", "color": "var(--body-text)"},
                         children=["Not sized yet",
                                   html.Button("+ Record your buy", id={"type": "pf-tx-open", "t": t, "k": "b",
                                                                        "v": "e"},
                                               n_clicks=0, type="button", style={**_PF_PRIMARY_BTN_STYLE,
                                                                                 "fontSize": "12px",
                                                                                 "padding": "4px 10px"})]),
                html.Div(style={"display": "flex", "justifyContent": "flex-end"}, children=html.Button(
                    "×", id={"type": "pf-remove-empty", "t": t}, n_clicks=0, type="button", title=f"Remove {t}",
                    className="pf-remove-btn", **{"aria-label": f"Remove {t}"}, style=_PF_ICON_BTN_STYLE)),
            ]))
            continue
        weight_bar = html.Div(style={"position": "relative", "flex": "1", "height": "4px",
                                     "backgroundColor": "var(--card-bg-2)", "borderRadius": "2px"},
                              children=[html.Div(style={"height": "4px", "borderRadius": "2px", "backgroundColor": color,
                                                        "width": f"{r['weight'] / max_weight * 100:.1f}%"})]
                              + ([html.Div(className="pf-target-tick",
                                           title=f"Target {r['target']:g}%",
                                           style={"left": f"{min(r['target'] / max_weight, 1) * 100:.1f}%"})]
                                 if r["target"] else []))
        weight_text = f"{r['weight']:.1f}%"
        out.append(html.Div(className="pf-hrow", children=[
            html.Div(className="pf-row", style={**_PF_ROW_STYLE, "gridTemplateColumns": _PF_OPEN_GRID}, children=[
                _pf_security_cell(t, i, titles, color, "o", opened=t in insights,
                                  sub=f"{len(r['lots'])} transactions" if len(r["lots"]) > 1 else None),
                html.Span(_pf_shares(r["shares"]), style={**_PF_NUM_STYLE, "color": "var(--text)"}),
                html.Span(_pf_price(r["avg"]), style={**_PF_NUM_STYLE, "color": "var(--body-text)"}),
                html.Span(_pf_price(r["price"]), style={**_PF_NUM_STYLE, "color": "var(--text)"}),
                html.Span(_pf_usd(r["value"]), style={**_PF_NUM_STYLE, "color": "var(--text)"}),
                html.Div(style={"display": "flex", "alignItems": "center", "gap": "8px"}, children=[
                    weight_bar,
                    html.Span(weight_text, style={"fontFamily": _MONO, "fontSize": "12px", "minWidth": "42px",
                                                  "textAlign": "right", "color": "var(--text)"}),
                ]),
                html.Span(_pf_signed_pct(r["day_pct"]), style={**_PF_NUM_STYLE, "color": _pf_tone(r["day_pct"])}),
                _pf_return_cell(r),
                _pf_trade_buttons(t),
            ]),
            _pf_detail(r, "o", insights.get(t), opened=t in insights),
        ]))
    out.append(_pf_cash_row(totals, max_weight))
    return out


def _pf_cash_row(totals, max_weight=100.0):
    return html.Div(className="pf-row", style={**_PF_ROW_STYLE, "gridTemplateColumns": _PF_OPEN_GRID}, children=[
        html.Div(style={"display": "flex", "gap": "8px", "alignItems": "center"}, children=[
            html.Span(className="pf-chev-spacer"),
            html.Span(className="pf-alloc-cash", style={"width": "8px", "height": "8px", "borderRadius": "2px",
                                                        "flex": "none", "backgroundColor": _PF_CASH_COLOR}),
            html.Span("Cash", style={"fontWeight": "500", "width": "50px"}),
            html.Span("uninvested", title="Buys can be paid from it and sales added to it",
                      style={"color": "var(--body-text)",
                                                                       "fontSize": "12px", "whiteSpace": "nowrap",
                                                                       "overflow": "hidden",
                                                                       "textOverflow": "ellipsis"}),
        ]),
        html.Div(className="pf-input-box pf-compact", style={**_PF_INPUT_BOX_STYLE, "gridColumn": "4 / span 2",
                                                             "padding": "0 8px", "height": "32px"},
                 title="Cash in this portfolio. Edit it any time.",
                 children=[html.Span("$", style={"fontFamily": _MONO, "color": "var(--body-text)"}),
                           dcc.Input(id="pf-cash-input", type="number", min=0, step="any", debounce=True,
                                     className="pf-bare-input", value=round(totals["cash"], 2),
                                     style=_PF_BARE_INPUT_STYLE)]),
        html.Div(style={"display": "flex", "alignItems": "center", "gap": "8px"}, children=[
            html.Div(style={"flex": "1", "height": "4px", "backgroundColor": "var(--card-bg-2)", "borderRadius": "2px"},
                     children=html.Div(className="pf-alloc-cash",
                                       style={"height": "4px", "borderRadius": "2px", "backgroundColor": _PF_CASH_COLOR,
                                              "width": f"{totals['cash_weight'] / max_weight * 100:.1f}%"})),
            html.Span(f"{totals['cash_weight']:.1f}%", style={"fontFamily": _MONO, "fontSize": "12px",
                                                              "minWidth": "42px", "textAlign": "right"}),
        ]),
    ])


def _pf_closed_table(rows, titles):
    closed = [(i, r) for i, r in enumerate(rows) if r["status"] == "closed"]
    head = _pf_head([("Security", False, None), ("Held", False, None), ("Paid", True, "All buys"),
                     ("Sold for", True, "All sales"), ("Dividends", True, None),
                     ("Return", True, "Realized gain + dividends, and as a % of what you paid")], _PF_CLOSED_GRID)
    if not closed:
        return [head, html.Div("Nothing sold off yet. A position you sell all of moves here, with its realized "
                               "gain and full history.",
                               style={"padding": "18px 20px", "fontSize": "13px", "color": "var(--body-text)"})]
    out = [head]
    for i, r in closed:
        held = (f"{_pf_day(r['first'])} – {_pf_day(r['last'])}" if r["first"] and r["first"] != r["last"]
                else _pf_day(r["last"]) if r["last"] else "—")
        out.append(html.Div(className="pf-hrow", children=[
            html.Div(className="pf-row", style={**_PF_ROW_STYLE, "gridTemplateColumns": _PF_CLOSED_GRID}, children=[
                _pf_security_cell(r["t"], i, titles, "var(--border)", "c"),
                html.Span(held, style={"fontFamily": _MONO, "fontSize": "12px", "color": "var(--body-text)"}),
                html.Span(_pf_usd(r["bought"]), style={**_PF_NUM_STYLE, "color": "var(--text)"}),
                html.Span(_pf_usd(r["proceeds"]), style={**_PF_NUM_STYLE, "color": "var(--text)"}),
                html.Span(_pf_usd(r["dividends"]) if r["dividends"] else "—",
                          style={**_PF_NUM_STYLE, "color": "var(--body-text)"}),
                _pf_return_cell(r),
            ]),
            _pf_detail(r, "c"),
        ]))
    return out


def _pf_tx_table(rows, titles):
    """Every transaction in the portfolio, newest first."""
    head = _pf_head([("Date", False, None), ("Type", False, None), ("Security", False, None),
                     ("Shares", True, None), ("Price", True, None), ("Amount", True, None),
                     ("Realized", True, "A sale's gain over the average cost of the shares sold"),
                     ("", False, None)], _PF_TXLIST_GRID)
    items = [(r["t"], lot) for r in rows for lot in r["lots"]]
    if not items:
        return [head, html.Div("No transactions yet.", style={"padding": "18px 20px", "fontSize": "13px",
                                                              "color": "var(--body-text)"})]
    items.sort(key=lambda x: (x[1]["d"] or date.min, x[1]["i"]), reverse=True)
    out = [head]
    for n, (t, lot) in enumerate(items):
        realized = lot.get("realized")
        out.append(html.Div(className="pf-row", style={**_PF_ROW_STYLE, "gridTemplateColumns": _PF_TXLIST_GRID},
                            children=[
            html.Span(_pf_day(lot["d"]) if lot["d"] else "Date unknown",
                      className=None if lot["d"] else "pf-missing",
                      style={"fontFamily": _MONO, "fontSize": "12px"}),
            _pf_tx_kind_badge(lot["k"]),
            html.Div(style={"display": "flex", "gap": "8px", "alignItems": "center", "minWidth": "0"}, children=[
                _pf_link("company", t, f"a{n}", t, style={"width": "50px", "flex": "none"},
                         title=f"Open {t} in Companies"),
                html.Span(_pf_short_name(titles.get(t, ""), 26),
                          style={"color": "var(--body-text)", "whiteSpace": "nowrap", "overflow": "hidden",
                                 "textOverflow": "ellipsis"}),
            ]),
            html.Span(_pf_shares(lot["sh"]), style=_PF_NUM_STYLE),
            html.Span(_pf_cents(lot["px"]), style=_PF_NUM_STYLE),
            html.Span(_pf_cents(lot["amount"]), style=_PF_NUM_STYLE),
            html.Span(_pf_signed_cents(realized) if realized is not None else "",
                      style={**_PF_NUM_STYLE, "color": _pf_tone(realized)}),
            _pf_tx_actions(t, lot, "a"),
        ]))
    return out


def _pf_dividends_table(rows, totals, titles):
    """Dividends received (one row per ex-dividend date and holding,
    newest first), under the projected income."""
    events = [(r["t"], ev) for r in rows for ev in r["div_events"]]
    income = totals["income"]
    summary = []
    if income:
        summary.append(html.Span([
            "Projected income ", html.Span(f"{_pf_cents(income)}/yr", style={"fontFamily": _MONO,
                                                                         "color": "var(--text)"}),
            f" · {totals['income_yield']:.2f}% yield on your holdings" if totals["income_yield"] else ""]))
        payers = sorted((r for r in rows if r["income"]), key=lambda r: -r["income"])
        summary.append(html.Span(" · ".join(f"{r['t']} {_pf_usd(r['income'])}" for r in payers[:6])
                                 + (f" +{len(payers) - 6} more" if len(payers) > 6 else ""),
                                 style={"fontFamily": _MONO, "fontSize": "11px"}))
    summary.append(html.Span(
        "Projected from the past 12 months' dividends per share on what you hold now. Received: cash dividends "
        "on the shares you held going into each ex-dividend date.", style={"fontSize": "11px"}))
    head_note = html.Div(summary, style={"display": "flex", "flexDirection": "column", "gap": "4px",
                                         "padding": "12px 20px", "fontSize": "12px", "color": "var(--body-text)",
                                         "borderBottom": _PF_ROW_LINE})
    head = _pf_head([("Ex-date", False, None), ("Security", False, None),
                     ("Shares", True, "Shares held going into the ex-dividend date"),
                     ("Per share", True, None), ("Amount", True, None)], _PF_DIV_GRID)
    if not events:
        return [head_note, html.Div("No dividends received yet.", style={
            "padding": "18px 20px", "fontSize": "13px", "color": "var(--body-text)"})]
    events.sort(key=lambda x: x[1]["d"], reverse=True)
    out = [head_note, head]
    for t, ev in events:
        out.append(html.Div(className="pf-row", style={**_PF_ROW_STYLE, "gridTemplateColumns": _PF_DIV_GRID},
                            children=[
            html.Span(_pf_day(ev["d"]), style={"fontFamily": _MONO, "fontSize": "12px"}),
            html.Div(style={"display": "flex", "gap": "8px", "alignItems": "center", "minWidth": "0"}, children=[
                # Plain text, not a _pf_link: a list can run to hundreds of
                # rows, and each pattern-matching button slows the page's
                # re-renders. The ticker links from Open / Closed.
                html.Span(t, style={"width": "50px", "flex": "none", "fontFamily": _MONO,
                                    "fontWeight": "600", "color": "var(--text)"}),
                html.Span(_pf_short_name(titles.get(t, ""), 30),
                          style={"color": "var(--body-text)", "whiteSpace": "nowrap", "overflow": "hidden",
                                 "textOverflow": "ellipsis"}),
            ]),
            html.Span(_pf_shares(ev["shares"]), style=_PF_NUM_STYLE),
            html.Span(f"${ev['per_share']:,.4f}".rstrip("0").rstrip(".") if ev["per_share"] < 0.1
                      else _pf_cents(ev["per_share"]), style=_PF_NUM_STYLE),
            html.Span(_pf_cents(ev["amount"]), style={**_PF_NUM_STYLE, "color": "var(--up)"}),
        ]))
    return out


def _pf_when(ts, intraday):
    """A chart bar's time, for the Performance card."""
    if intraday:
        return f"{ts:%a} {ts.hour % 12 or 12}:{ts:%M} {'pm' if ts.hour >= 12 else 'am'}"
    day = ts if isinstance(ts, date) else ts.date()
    return f"{day:%b} {day.day}, {day.year}"


def _pf_range_returns(perf):
    """(your return, the S&P 500's) over the range, in %: the gain over the
    starting value plus money added (portfolio.performance's "ret"), so it
    shares the dollar gain's sign. Time-weighted in the unlikely case
    there's nothing to divide by."""
    if perf["ret"] is not None:
        bench = perf["bench_ret"]
        return perf["ret"] * 100, (bench * 100 if bench is not None else None)
    bench = perf["bench_twr"]
    return perf["twr"] * 100, (bench * 100 if bench is not None else None)


def _pf_performance_body(perf, irr, range_key):
    """The Performance card: the range's simple return, the same money in
    the S&P 500, the time-weighted return, the largest drop, the
    annualized money-weighted return since the first buy, and each
    holding's contribution over the range."""
    def stat(label, value, sub, color="var(--text)", title=None):
        return html.Div(style={"display": "flex", "flexDirection": "column", "gap": "4px", "minWidth": "0"},
                        title=title, children=[
            html.Span(label, style=_PF_LABEL_STYLE),
            html.Span(value, style={"fontFamily": _MONO, "fontSize": "19px", "color": color}),
            html.Span(sub, style={"fontSize": "12px", "color": "var(--body-text)"}),
        ])

    if perf is None:
        return html.Div("Record a buy to see how your holdings perform." if irr is None
                        else "Nothing was held in this period.",
                        style={"padding": "18px 20px", "fontSize": "13px", "color": "var(--body-text)"})
    ret, bench = _pf_range_returns(perf)
    stats = [stat("Your return", _pf_signed_pct(ret), "gain on your starting value plus money added",
                  _pf_tone(ret), title="What your money made over the period (dividends included), over what you "
                                       "had in at the start plus what you put in. New money isn't counted as gain.")]
    if bench is not None:
        diff = ret - bench
        stats.append(stat("S&P 500", _pf_signed_pct(bench),
                          ("you're " + (f"{abs(diff):.1f} pts ahead" if diff > 0 else f"{abs(diff):.1f} pts behind")
                           if abs(diff) >= 0.05 else "level with it"),
                          _pf_tone(bench),
                          title="The same money put into SPY on the same days" + (
                              ", price only" if perf["intraday"] else ", dividends included")))
    twr = perf["twr"] * 100
    stats.append(stat("Investment performance", _pf_signed_pct(twr), "time-weighted — ignores when money moved",
                      _pf_tone(twr), title="Each day's return on what you held that day, chained together: how your "
                                           "picks did, whatever the size and timing of your buys and sales. Can "
                                           "differ in sign from your return when money moved mid-period."))
    dd = perf["drawdown"]
    stats.append(stat("Largest drop", _pf_signed_pct(dd["pct"] * 100, 1) if dd else "None",
                      f"{_pf_when(dd['peak'], perf['intraday'])} → {_pf_when(dd['trough'], perf['intraday'])}"
                      if dd else "never below a previous high", "var(--down)" if dd else "var(--text)",
                      title="The biggest fall from a high point to a later low, on the time-weighted return"))
    if irr is not None:
        if irr["years"] >= 1:
            stats.append(stat("Annual return", f"{_pf_signed_pct(irr['rate'] * 100, 1)}/yr",
                              f"money-weighted, since {_pf_day(irr['since'])}", _pf_tone(irr["rate"]),
                              title="What your money earned per year, counting when you put it in and took it "
                                    "out (dividends included). Not tied to the chart's range."))
        else:
            so_far = ((1 + irr["rate"]) ** irr["years"] - 1) * 100
            stats.append(stat("Your return so far", _pf_signed_pct(so_far, 1),
                              f"money-weighted, since {_pf_day(irr['since'])} — shown per year after a year",
                              _pf_tone(so_far),
                              title="What your money has earned, counting when you put it in and took it out "
                                    "(dividends included). Not tied to the chart's range."))
    grid = html.Div(stats, style={"display": "grid", "gap": "16px 24px", "padding": "16px 20px",
                                  "gridTemplateColumns": "repeat(auto-fit, minmax(160px, 1fr))",
                                  "borderBottom": _PF_ROW_LINE})
    holdings = perf["holdings"]
    if not holdings:
        return grid
    biggest = max(abs(h["gain"]) for h in holdings) or 1.0
    ranked = [h for h in holdings if h["pct"] is not None]
    best = max(ranked, key=lambda h: h["pct"]) if len(ranked) > 1 else None
    worst = min(ranked, key=lambda h: h["pct"]) if len(ranked) > 1 else None
    rows = []
    for h in holdings:
        width = abs(h["gain"]) / biggest * 50
        up = h["gain"] >= 0
        tags = []
        if best is not None and h is best and h["pct"] > 0:
            tags.append(html.Span("Best", className="pf-badge buy"))
        if worst is not None and h is worst and h["pct"] < 0:
            tags.append(html.Span("Worst", className="pf-badge sell"))
        rows.append(html.Div(className="pf-row", style={**_PF_ROW_STYLE, "gridTemplateColumns": _PF_CONTRIB_GRID,
                                                        "padding": "8px 20px"}, children=[
            html.Div([html.Span(h["t"], style={"fontFamily": _MONO, "fontWeight": "500"}), *tags],
                     style={"display": "flex", "gap": "8px", "alignItems": "center"}),
            html.Div(className="pf-contrib-track", children=html.Div(
                className="pf-contrib-bar " + ("up" if up else "down"),
                style={"width": f"{width:.2f}%", "left" if up else "right": "50%"})),
            html.Span(_pf_signed_usd(h["gain"]) if abs(h["gain"]) >= 0.5 else "$0",
                      style={**_PF_NUM_STYLE, "color": _pf_tone(h["gain"])}),
            html.Span(_pf_signed_pct(h["pct"] * 100, 1) if h["pct"] is not None else "—",
                      style={**_PF_NUM_STYLE, "fontSize": "12px", "color": _pf_tone(h["pct"])}),
        ]))
    head = html.Div(style={**_PF_TABLE_HEAD_STYLE, "gridTemplateColumns": _PF_CONTRIB_GRID}, children=[
        html.Span("Contribution", title="What each holding made over the range: its change in value plus "
                                        "dividends, less money put in"),
        html.Span(),
        html.Span("Gain", style={"textAlign": "right"}),
        html.Span("Return", style={"textAlign": "right"},
                  title="Its gain over what it was worth at the start plus what you put in. Best / Worst are "
                        "by this %"),
    ])
    return [grid, head, *rows]


def _pf_congress_summary(trades):
    if not trades:
        return "—", "var(--body-text)"
    buys = sum(1 for t in trades if t["side"] == "buy")
    sells = len(trades) - buys
    parts = ([f"{buys} buy{'s' if buys != 1 else ''}"] if buys else []) + \
            ([f"{sells} sell{'s' if sells != 1 else ''}"] if sells else [])
    color = "var(--up)" if buys > sells else "var(--down)" if sells > buys else "var(--body-text)"
    return " · ".join(parts), color


def _sidebar_watch_tickers(watch_items):
    """Company tickers on the sidebar watchlist (watchlist-store), in order."""
    out = []
    for i in watch_items or []:
        if isinstance(i, dict) and i.get("kind") == "company":
            t = str(i.get("key") or "").strip().upper()
            if _PF_TICKER_RE.match(t) and t not in out:
                out.append(t)
    return out


def _pf_watch_tickers(portfolio, watch_items):
    """What a portfolio's Watchlist section shows: its own watch tickers,
    then the sidebar watchlist's stocks -- minus anything already held.
    The sidebar ones are merged in at render time, never copied into the
    portfolio, so the two lists can't drift apart."""
    held = {h["t"] for h in portfolio["holdings"]}
    out = []
    for t in portfolio["watch"] + _sidebar_watch_tickers(watch_items):
        if t not in held and t not in out:
            out.append(t)
    return out


def _pf_watch_rows(watch, quotes, titles, index, congress):
    if not watch:
        return html.Div("Nothing on this portfolio's watchlist. Add tickers you're tracking but haven't bought "
                        "— stocks on your sidebar Watchlist show up here too.",
                        style={"padding": "18px 20px", "fontSize": "13px", "color": "var(--body-text)",
                               "borderBottom": _PF_ROW_LINE})
    right = {"textAlign": "right"}
    head = html.Div(style={**_PF_TABLE_HEAD_STYLE, "gridTemplateColumns": _PF_WATCH_GRID}, children=[
        html.Span("Security"), html.Span("Price", style=right), html.Span("Day", style=right),
        html.Span("Funds", style=right, title=f"How many of the {index.manager_count} largest 13F filers we track "
                                               "hold it among their top positions"),
        html.Span("Congress 90d", style=right), html.Span(), html.Span(),
    ])
    rows = []
    for i, t in enumerate(watch):
        q = quotes.get(t) or {}
        cong_text, cong_color = _pf_congress_summary(congress.get(t))
        rows.append(html.Div(className="pf-row", style={**_PF_ROW_STYLE, "gridTemplateColumns": _PF_WATCH_GRID},
                             children=[
            html.Div(style={"display": "flex", "gap": "10px", "alignItems": "center", "minWidth": "0"}, children=[
                _pf_link("company", t, f"w{i}", t, style={"width": "52px", "flex": "none"},
                         title=f"Open {t} in Companies"),
                html.Span(_pf_short_name(titles.get(t, "")), style={"color": "var(--body-text)", "whiteSpace": "nowrap",
                                                                    "overflow": "hidden", "textOverflow": "ellipsis"}),
            ]),
            html.Span(f"${q['price']:,.2f}" if q.get("price") else "—", style={**_PF_NUM_STYLE, "color": "var(--text)"}),
            html.Span(_pf_signed_pct(q.get("day_pct")), style={**_PF_NUM_STYLE, "color": _pf_tone(q.get("day_pct"))}),
            html.Span(str(index.holder_counts.get(t, 0)), style={**_PF_NUM_STYLE, "color": "var(--text)"}),
            html.Span(cong_text, style={**_PF_NUM_STYLE, "fontSize": "12px", "color": cong_color}),
            html.Button("Buy…", id={"type": "pf-tx-open", "t": t, "k": "b", "v": "w"}, n_clicks=0, type="button",
                        className="pf-header-btn", title=f"Record a buy of {t}",
                        **{"aria-label": f"Record a buy of {t}"}, style=_PF_SECONDARY_BTN_STYLE),
            html.Button("×", id={"type": "pf-watch-remove", "t": t}, n_clicks=0, type="button",
                        title=f"Remove {t} from watchlist", className="pf-remove-btn",
                        **{"aria-label": f"Remove {t} from watchlist"}, style=_PF_ICON_BTN_STYLE),
        ]))
    return html.Div(style={"overflowX": "auto"}, children=html.Div(style={"minWidth": "760px"}, children=[head] + rows))


_PF_ACTIVITY_LIMIT = 8
_PF_MOVES_PER_TICKER = 2


def _pf_activity(held, index, congress):
    """Newest-first list of what tracked funds (latest 13F) and members of
    Congress (last 90 days) did in the held tickers. Each ticker contributes
    at most _PF_MOVES_PER_TICKER fund moves -- the biggest by fund weight --
    so a widely-held stock doesn't crowd out the rest."""
    items = []
    for t in held:
        moves = sorted(index.moves.get(t, []), key=lambda m: -m["weight"])[:_PF_MOVES_PER_TICKER]
        for m in moves:
            name = _short_manager_name(m["manager"])
            if m["kind"] == "new":
                text = f"{name} opened a position, {m['weight']:.1f}% of fund"
            else:
                verb = "added" if m["kind"] == "added" else "trimmed"
                text = f"{name} {verb} {abs(m['change_pct']):.0f}%, now {m['weight']:.1f}% of fund"
            try:
                when = date.fromisoformat(m["date"])
            except (TypeError, ValueError):
                when = None
            items.append({"t": t, "text": text, "src": "13F", "date": when,
                          "up": m["kind"] != "trimmed", "link": ("manager", m["cik"])})
        # One line per member and direction (trades come newest first, so
        # the first seen carries the latest date); repeat trades add up.
        grouped = {}
        for tr in congress.get(t, []):
            g = grouped.setdefault((tr["member_key"], tr["side"]), {**tr, "n": 0, "low": 0, "high": 0})
            g["n"] += 1
            g["low"] += tr["low"] or 0
            g["high"] += tr["high"] or 0
        for g in list(grouped.values())[:3]:
            verb = "bought" if g["side"] == "buy" else "sold"
            chamber = {"house": "House", "senate": "Senate"}.get(g["chamber"], "Congress")
            times = f" in {g['n']} trades" if g["n"] > 1 else ""
            items.append({"t": t, "text": f"{g['member']} {verb} {_pf_money_range(g['low'], g['high'])}{times}",
                          "src": f"Congress · {chamber}", "date": g["date"], "up": g["side"] == "buy",
                          "link": ("politician", g["member_key"])})
    if not items:
        return html.Div("No recent fund moves or Congress trades in these tickers." if held
                        else "Add holdings to see what funds and Congress are doing in them.",
                        style={"padding": "16px 20px", "fontSize": "13px", "color": "var(--body-text)"})
    items.sort(key=lambda it: it["date"] or date.min, reverse=True)
    out = []
    for i, it in enumerate(items[:_PF_ACTIVITY_LIMIT]):
        kind, key = it["link"]
        out.append(html.Div(
            style={"display": "grid", "gridTemplateColumns": "52px minmax(0,1fr) auto", "gap": "10px",
                   "alignItems": "baseline", "padding": "11px 20px", "borderBottom": _PF_ROW_LINE,
                   "fontSize": "13px"},
            children=[
                html.Span(it["t"], style={"fontFamily": _MONO, "fontWeight": "500"}),
                html.Div(style={"display": "flex", "flexDirection": "column", "gap": "2px", "minWidth": "0"},
                         children=[
                             _pf_link(kind, key, f"a{i}", it["text"],
                                      style={"fontFamily": "inherit", "fontWeight": "400", "color": "var(--text)"},
                                      title="Open in " + ("Managers" if kind == "manager" else "Politicians")),
                             html.Span(it["src"], style={"fontSize": "11px", "fontFamily": _MONO,
                                                         "color": "var(--up)" if it["up"] else "var(--down)"}),
                         ]),
                html.Span(f"{it['date']:%b} {it['date'].day}" if it["date"] else "",
                          style={"fontFamily": _MONO, "fontSize": "11px", "color": "var(--body-text)",
                                 "whiteSpace": "nowrap"}),
            ]))
    return out


def _pf_overlap(rows, index):
    weights = {r["t"]: r["holdings_weight"] for r in rows if r["holdings_weight"] > 0}
    funds = portfolio_data.closest_funds(weights, index) if weights else []
    if not funds:
        return html.Div("Record some buys to compare your holdings with tracked funds." if not weights
                        else "No tracked fund holds these tickers among its top positions.",
                        style={"padding": "16px 20px", "fontSize": "13px", "color": "var(--body-text)"})
    out = []
    for i, f in enumerate(funds):
        shared = f["shared"]
        shared_text = "Shared: " + ", ".join(shared[:6]) + (f" +{len(shared) - 6}" if len(shared) > 6 else "")
        out.append(html.Button(
            id={"type": "pf-link", "kind": "manager", "key": f["cik"], "idx": f"o{i}"}, n_clicks=0, type="button",
            className="pf-row", title=f"Open {f['name']} in Managers",
            style={"display": "flex", "flexDirection": "column", "gap": "6px", "padding": "11px 20px",
                   "borderTop": "none", "borderLeft": "none", "borderRight": "none", "borderBottom": _PF_ROW_LINE,
                   "fontSize": "13px", "cursor": "pointer", "width": "100%", "backgroundColor": "transparent",
                   "color": "var(--text)", "fontFamily": "inherit", "textAlign": "left"},
            children=[
                html.Div(style={"display": "flex", "justifyContent": "space-between", "gap": "10px", "width": "100%"},
                         children=[html.Span(_short_manager_name(f["name"]), style={"fontWeight": "500"}),
                                   html.Span(f"{f['overlap']:.1f}%", style={"fontFamily": _MONO})]),
                html.Div(style={"height": "4px", "backgroundColor": "var(--card-bg-2)", "borderRadius": "2px",
                                "width": "100%"},
                         children=html.Div(style={"height": "4px", "borderRadius": "2px",
                                                  "backgroundColor": "var(--body-text)",
                                                  "width": f"{min(100.0, f['overlap']):.1f}%"})),
                html.Span(shared_text, style={"fontSize": "11px", "color": "var(--body-text)", "fontFamily": _MONO}),
            ]))
    return out


_PF_CHIP_STYLE = {"fontFamily": _MONO, "fontSize": "12px", "padding": "5px 10px", "borderRadius": "999px",
                  "border": "1px solid var(--border)", "color": "var(--body-text)", "cursor": "pointer",
                  "whiteSpace": "nowrap", "backgroundColor": "transparent"}
_PF_SUGGEST_CARD_STYLE = {**_SUGGESTIONS_CARD_STYLE, "padding": "10px", "display": "flex", "flexWrap": "wrap",
                          "gap": "8px"}


def _pf_suggestions_dropdown(query, exclude, id_type, limit=5):
    """The dropdown under an add box: up to `limit` ticker pills -- matches
    for what's typed (a single letter matches ticker prefixes, so F or T
    aren't buried by a name search), or before typing, the stocks the most
    tracked funds hold -- leaving out tickers in `exclude` (already held /
    watched). None (no dropdown) when there's nothing to suggest."""
    q = (query or "").strip()
    try:
        companies = load_ticker_map(_session)
    except requests.RequestException:
        return None  # a transient SEC hiccup shouldn't break typing
    if len(q) >= 2:
        matches = [c["ticker"].upper() for c in search_companies(q, companies, limit=limit + len(exclude))]
    elif q:
        qu = q.upper()
        matches = sorted({c["ticker"].upper() for c in companies if c["ticker"].upper().startswith(qu)},
                         key=lambda t: (len(t), t))
    else:
        index = portfolio_data.holders_index(companies)
        matches = [t for t, _n in index.holder_counts.most_common(limit + len(exclude))]
    titles = _pf_ticker_titles()
    chips = []
    for t in dict.fromkeys(matches):
        if t in exclude:
            continue
        first_word = (titles.get(t) or "").split(" ")[0].rstrip(",.")
        chips.append(html.Button(f"{t} · {first_word}" if first_word else t, id={"type": id_type, "t": t},
                                 n_clicks=0, type="button", className="pf-chip", style=_PF_CHIP_STYLE,
                                 title=titles.get(t) or t))
        if len(chips) >= limit:
            break
    if not chips:
        return None
    label = [] if q else [html.Div("Most held by tracked funds", style={**_PF_LABEL_STYLE, "flexBasis": "100%"})]
    return html.Div(label + chips, style=_PF_SUGGEST_CARD_STYLE)


def _empty_portfolio_figure(theme):
    colors = _chart_colors(theme)
    fig = go.Figure()
    fig.update_layout(height=240, paper_bgcolor=colors["surface"], plot_bgcolor=colors["surface"],
                      margin=dict(l=0, r=0, t=0, b=0), xaxis=dict(visible=False), yaxis=dict(visible=False))
    return fig


def build_portfolio_figure(frame, ret, theme="dark", mobile=False, range_key="1Y"):
    """The value chart: what the holdings were worth at each bar (green or
    red by the range's return, `ret` -- the % in the headline), over a
    dashed line of the net money put in, and a line for the same money put
    into the S&P 500 instead (portfolio.performance's frame)."""
    colors = _chart_colors(theme)
    up = ret >= 0
    color = _PRICE_UP_COLOR if up else _PRICE_DOWN_COLOR
    # Fit the axis to value and the S&P line. Net invested joins only if it
    # doesn't flatten them: on a day or a week it is usually far below.
    cols = ["value"] + (["bench"] if frame["bench"].notna().any() else [])
    lo = float(min(frame[c].min() for c in cols))
    hi = float(max(frame[c].max() for c in cols))
    lo_all, hi_all = min(lo, float(frame["invested"].min())), max(hi, float(frame["invested"].max()))
    if hi_all - lo_all <= 2 * (hi - lo):
        lo, hi = lo_all, hi_all
    pad = (hi - lo) * 0.08 or max(hi * 0.01, 1)
    intraday = range_key in portfolio_data.INTRADAY_RANGES
    x = list(frame.index)
    traces = [
        go.Scatter(x=x, y=frame["value"].values, mode="lines", name="Value",
                   line=dict(width=1.8, color=color), fill="tozeroy",
                   fillcolor="rgba(34,197,94,0.12)" if up else "rgba(239,68,68,0.12)",
                   hovertemplate="Value %{y:$,.0f}<extra></extra>"),
        go.Scatter(x=x, y=frame["invested"].values, mode="lines", name="Net invested", line_shape="hv",
                   line=dict(width=1.2, color=colors["muted_text"], dash="dash"),
                   hovertemplate="Net invested %{y:$,.0f}<extra></extra>"),
    ]
    if "bench" in cols:
        traces.append(go.Scatter(x=x, y=frame["bench"].values, mode="lines", name="S&P 500",
                                 line=dict(width=1.3, color=_PF_BENCH_COLOR, dash="dot"),
                                 hovertemplate="S&P 500 %{y:$,.0f}<extra></extra>"))
    fig = go.Figure(traces)
    # Intraday: no dead space overnight / over weekends (as the price chart).
    rangebreaks = [dict(bounds=["sat", "mon"])]
    if range_key == "1W":
        rangebreaks.append(dict(bounds=[16, 9.5], pattern="hour"))
    fig.update_layout(
        height=240, margin=dict(l=4, r=4, t=6, b=24) if mobile else dict(l=10, r=10, t=6, b=24),
        paper_bgcolor=colors["surface"], plot_bgcolor=colors["surface"], showlegend=False,
        hovermode="x unified", dragmode=False,
        hoverlabel=dict(bgcolor=colors["hover_bg"], bordercolor=colors["axis_line"],
                        font=dict(color=colors["primary_text"], size=12)),
        xaxis=dict(showgrid=False, showline=False, tickfont=dict(color=colors["muted_text"], size=11),
                   showspikes=True, spikemode="across", spikedash="dot", spikethickness=1,
                   spikecolor=colors["muted_text"], fixedrange=True,
                   hoverformat="%a %b %d, %I:%M %p" if intraday else "%b %d, %Y",
                   rangebreaks=rangebreaks if intraday else None),
        yaxis=dict(showgrid=False, zeroline=False, range=[max(lo - pad, 0) if lo >= 0 else lo - pad, hi + pad],
                   side="right", tickprefix="$", tickformat=",.0f", tickfont=dict(color=colors["muted_text"], size=11),
                   showticklabels=not mobile, fixedrange=True),
    )
    return fig


def _tracker_panel_style(view):
    return {"display": "block" if view == _DEFAULT_VIEW else "none"}


# --- Mascot -------------------------------------------------------------------
# The cat in the bottom-right corner. update_mascot_data hands the browser what
# its lines depend on (logged in? SPY's move today?); custom.js's renderMascot
# picks and rotates the speech-bubble lines, and handles dismissing it.
def _mascot():
    return html.Div(id="mascot", className="mascot", children=[
        dcc.Store(id="mascot-data"),
        dcc.Interval(id="mascot-refresh", interval=_MARKET_REFRESH_MS, n_intervals=0),
        html.Div(id="mascot-chat", className="mascot-chat", role="dialog",
                 **{"aria-label": "Chat with the Stockpick cat"}),
        html.Div(id="mascot-bubble", className="mascot-bubble"),
        # Both drawings share one canvas, so the happy one (shown on hover,
        # see custom.css) swaps in exactly over the other.
        html.Div(className="mascot-body", children=[
            html.Div(id="mascot-cat", className="mascot-cat", children=[
                html.Img(src="/assets/mascot.png", alt="", className="mascot-img mascot-img-plain"),
                html.Img(src="/assets/mascot-happy.png", alt="", className="mascot-img mascot-img-happy"),
                # Shown instead while it's napping (custom.js's "asleep" class).
                html.Img(src="/assets/mascot-sleep.png", alt="", className="mascot-img mascot-img-sleep"),
            ]),
            # Tucks the cat away (remembered in this browser); #mascot-show
            # brings it back.
            html.Button("\u00d7", id="mascot-hide", className="mascot-hide", title="Hide the cat",
                        **{"aria-label": "Hide the cat"}),
            # Opens the chat box (custom.js's renderMascot builds it in
            # #mascot-chat; answers come from cat_chat's /api/cat-chat).
            html.Button("\U0001F4AC", id="mascot-ask", className="mascot-ask", title="Ask me a question",
                        **{"aria-label": "Ask the cat a question"}),
        ]),
        html.Button(html.Img(src="/assets/mascot-happy.png", alt=""), id="mascot-show", className="mascot-show", title="Bring back the cat",
                    **{"aria-label": "Bring back the cat"}),
    ])


@app.callback(
    Output("mascot-data", "data"),
    Input("page-load-trigger", "data"),
    Input("mascot-refresh", "n_intervals"),
)
def update_mascot_data(_trigger, _ticks):
    spy = fetch_day_change_pcts(["SPY"]).get("SPY")
    logged_in = bool(accounts.current_user.is_authenticated)
    return {"logged_in": logged_in,
            "spy_pct": round(spy, 2) if spy is not None else None,
            # For the chat box's POST to /api/cat-chat (cat_chat.init_routes).
            "csrf": accounts.generate_csrf(),
            "chat_limit": cat_chat.DAILY_LIMIT,
            "guest_limit": cat_chat.GUEST_DAILY_LIMIT}


app.clientside_callback(
    """function (data) {
        if (window.renderMascot) window.renderMascot(data);
        return window.dash_clientside.no_update;
    }""",
    Output("mascot-bubble", "title"),
    Input("mascot-data", "data"),
)


app.layout = html.Div(
    id="app-shell",
    children=[
        # storage_type="local" persists the choice in the browser's own
        # localStorage and re-hydrates it before any Python callback
        # runs -- see the two clientside callbacks right after this
        # layout for how a click updates it and how it's applied.
        dcc.Store(id="theme-store", storage_type="local", data="dark"),
        # See the Watchlist notes above _WATCHLIST_RECENT_DAYS for the item shape.
        dcc.Store(id="watchlist-store", storage_type="local", data=[]),
        # See the Portfolios notes above _MONO for both.
        dcc.Store(id="portfolios-store", storage_type="local", data=[]),
        dcc.Store(id="active-portfolio", storage_type="local", data=None),
        # The portfolio id the open pf-note was written for, if a note came
        # with switching to it (see hide_portfolio_note).
        dcc.Store(id="pf-note-owner", data=None),
        # Which view is open. Not persisted: the URL is what brings a
        # refreshed page back to the same place (see "URL routing").
        dcc.Store(id="active-view", data=_DEFAULT_VIEW),
        # What the URL asks for -- see assets/routes.js's request(). "route"
        # is what the server callbacks act on; "route-pop" is how routes.js
        # reports a back/forward.
        dcc.Store(id="route", data=None),
        dcc.Store(id="route-pop", data=None),
        # Kept in sync with the #app-shell mobile breakpoint (768px, see
        # custom.css) by the clientside callback below -- update_price_chart
        # reads it to turn off the price chart's click-drag zoom-box on
        # mobile, where a touch-drag meant to scrub across the chart (Plotly
        # hover already shows price/volume at the cursor as it moves) kept
        # triggering an accidental zoom instead.
        dcc.Store(id="viewport-is-mobile", data=False),
        # Exists purely as a guaranteed-no-other-writer trigger for the
        # viewport-is-mobile clientside callback below -- active-view
        # itself has an upstream producer (the sidebar nav clientside
        # callback), and chaining a second clientside callback off a prop
        # another one owns turned out not to fire reliably on initial load.
        # sync_account_on_load uses it the same way.
        dcc.Store(id="page-load-trigger", data=True),
        # Global (not inside a lazy panel -- see build_company_panel/
        # build_politician_panel below) so select_global_search_result can
        # always stash a pending pick regardless of whether its target
        # panel has been built yet. apply_pending_company_selection/
        # apply_pending_politician_selection (below) consume these once
        # the panel actually exists -- see those for why a direct write
        # from select_global_search_result alone isn't enough.
        dcc.Store(id="pending-company-selection", data=None),
        # Relocated here from inside _politician_tracker_children() for
        # the same reason -- select_member_from_summary/
        # update_politician_roster's use of this (set by a row click
        # inside an already-open Politicians panel) is unaffected, since
        # the panel necessarily already exists whenever those fire.
        dcc.Store(id="pending-member-selection", data=None),
        # Set by select_global_search_result (a top-search-bar pick) and
        # by select_member_from_summary (an in-panel Recent Trades/
        # Leaderboard row click) -- a plain sidebar nav click never
        # touches this, so the scroll-to-lookup clientside callback below
        # only fires for an actual member/company/manager pick, not every
        # navigation.
        dcc.Store(id="scroll-to-lookup-trigger", data=None),
        html.Div(id="scroll-to-lookup-sink", style={"display": "none"}),
        _mascot(),
        _build_sidebar(),
        html.Div(
            id="main-content",
            # position:relative anchors #panel-switch-spinner below (no
            # top/left offset of its own, so this doesn't otherwise change
            # main-content's own layout).
            style={"position": "relative"},
            children=[
                # Log in / Sign up (or email + Log out), filled in per
                # visitor by sync_account_on_load. Positioned by custom.css.
                html.Div(id="top-account-bar"),
                # Company/Politician panels start empty -- see
                # build_company_panel/build_politician_panel below, which
                # fill them in the first time each is actually visited,
                # instead of Dash having to mount and diff their entire
                # subtree (thousands of DOM nodes between the two) on
                # every single page load just to keep them ready unseen.
                # Manager is _DEFAULT_VIEW and stays eager, same as today.
                # Starts with a lightweight skeleton (headings + per-section
                # spinners) so opening the tab shows its outline immediately,
                # instead of a full-page overlay, while the real content
                # builds.
                html.Div(id="company-panel", style=_tracker_panel_style("company"),
                         children=_company_panel_skeleton()),
                html.Div(id="manager-panel", style=_tracker_panel_style("manager"),
                          children=html.Div(style=_APP_CONTENT_STYLE, children=_manager_tracker_children())),
                html.Div(id="politician-panel", style=_tracker_panel_style("politician"), children=None),
                html.Div(id="portfolio-panel", style=_tracker_panel_style("portfolio"),
                         children=_portfolio_panel_children()),
                # Below whichever panel is showing -- moved out of the
                # sidebar footer, where it took up room on every screen.
                # Privacy link at its right end -- discreet, but on every view
                # (the sidebar's links are hidden on mobile).
                html.Div(id="main-data-source",
                         style={"maxWidth": "1400px", "margin": "0 auto", "padding": "0 16px 24px",
                                "fontSize": "11px", "color": "var(--body-text)",
                                "display": "flex", "justifyContent": "space-between", "gap": "16px"},
                         children=[
                             html.Span("Data: SEC EDGAR 13F · House & Senate PTRs · OGE 278-Ts."),
                             html.A("Privacy", href="/privacy",
                                    style={"color": "var(--body-text)", "flexShrink": "0"}),
                         ]),
                # Hidden by default; shown briefly by the sidebar nav
                # clientside callback below the first time you switch to
                # Companies or Politicians in a session -- the very first
                # navigation there can be genuinely slow-to-respond (the
                # whole page's initial layout, all three trackers' worth,
                # is still being constructed in the background right
                # after page load), so this gives visible "something's
                # happening" feedback instead of the click just seeming to
                # do nothing for a moment. Every navigation after the
                # first is instant, same as Managers always is.
                html.Div(
                    id="panel-switch-spinner",
                    style={"display": "none", "position": "absolute", "inset": "0",
                           "backgroundColor": "var(--bg)", "zIndex": "50"},
                    children=html.Div(
                        # inset:0 alone centers within this box's OWN
                        # height, which (it covers the full scrollable
                        # panel, not just one viewport) can be several
                        # times taller than the screen -- landing the
                        # spinner itself well below the fold instead of
                        # visibly on screen. position:fixed centers this
                        # inner wrapper on the actual browser viewport
                        # instead, regardless of scroll position or how
                        # far down the page main-content starts (on
                        # mobile, below the sidebar's nav/search row).
                        # inset (not width:100vw/height:100vh) -- vw units
                        # include the scrollbar's width, which on a page
                        # without one yet can itself trigger a horizontal
                        # scrollbar and overflow.
                        style={"position": "fixed", "inset": "0",
                               "display": "flex", "alignItems": "center", "justifyContent": "center"},
                        children=html.Div(className="spinner"),
                    ),
                ),
            ],
        ),
    ],
)


# Builds the Company/Politician panels' real content the first time each
# is actually visited (see app.layout above) -- State on the panel's own
# current children is the "already built" guard, so this only ever runs
# once per panel per session and leaves whatever's there (including any
# ticker/DCF input the user's since changed) alone on every later visit,
# rather than re-fetching/rebuilding and wiping it out. The panels' own
# structure/ids are unchanged from before this was lazy -- everything
# that already reacted to them (price chart, DCF, search) keeps working
# exactly as it did when they were built eagerly, just later.
#
# Triggered off active-view rather than the sidebar nav button's
# n_clicks: active-view is the one signal every "switch to this view"
# path already sets -- the sidebar nav click, and also
# select_global_search_result jumping here from a global search result
# without ever clicking the nav button itself. Keying off the nav click
# specifically meant a global-search jump to a never-yet-visited panel
# switched the view's visibility but never actually built it, leaving a
# permanently blank panel.
@app.callback(
    Output("company-panel", "children"),
    Input("active-view", "data"),
    State("company-panel", "children"),
    State("pending-company-selection", "data"),
    prevent_initial_call=True,
)
def build_company_panel(active_view, existing_children, pending_ticker):
    # The panel starts out holding _company_panel_skeleton, which counts as
    # "not built yet" -- only real content already there means skip.
    is_skeleton = isinstance(existing_children, dict) and \
        (existing_children.get("props") or {}).get("id") == _COMPANY_SKELETON_ID
    if active_view != "company" or (existing_children and not is_skeleton):
        raise PreventUpdate
    # A company already picked is built in from the start, rather than loading
    # the default one first only to replace it.
    return html.Div(id="company-content", style=_APP_CONTENT_STYLE,
                    children=_company_tracker_children(pending_ticker))


@app.callback(
    Output("politician-panel", "children"),
    Input("active-view", "data"),
    State("politician-panel", "children"),
    State("pending-member-selection", "data"),
    State("route", "data"),
    prevent_initial_call=True,
)
def build_politician_panel(active_view, existing_children, pending, route):
    if active_view != "politician" or existing_children:
        raise PreventUpdate
    pending = pending or _route_politician_key(route)
    return html.Div(style=_APP_CONTENT_STYLE, children=_politician_tracker_children(pending))


# Drives the sidebar nav: which tracker panel is visible and each nav
# row's active styling. Clientside (not a server round-trip) for the same
# reason the theme toggle below is -- instant visual feedback on click.
# Guarded on all three n_clicks being falsy so the initial call Dash
# fires for every clientside callback on page load doesn't fight the
# styles already baked into the layout above (_DEFAULT_VIEW).
app.clientside_callback(
    """
    function(nManagers, nCongress, nCompanies) {
        if (!nManagers && !nCongress && !nCompanies) {
            return Array(11).fill(window.dash_clientside.no_update);
        }
        const trig = window.dash_clientside.callback_context.triggered_id;
        const view = trig === "nav-managers" ? "manager" : trig === "nav-congress" ? "politician" : "company";

        // Manager starts pre-visited (it's the default view, already
        // rendered on page load) -- Companies/Politicians only show this
        // once, the first time you actually switch to each, covering
        // the panel swap below rather than gating it: the swap itself
        // still happens immediately, on the same click, same as always;
        // this is a purely visual overlay for the moment right after
        // that, while build_company_panel/build_politician_panel
        // (dash_app.py) are still building that panel's content for the
        // first time. Hidden by the panel-content-arrived callback right
        // below this one, not a fixed timer -- that panel now starts
        // with no content at all rather than just being slow to paint,
        // so there's no fixed delay that's reliably "long enough."
        window.__visitedViews = window.__visitedViews || new Set(["manager"]);
        const spinner = document.getElementById("panel-switch-spinner");
        // Companies shows its own skeleton (see _company_panel_skeleton)
        // instead of this full-page overlay.
        if (spinner && !window.__visitedViews.has(view) && view !== "company") {
            // "block", not "flex" -- the centering flex properties live
            // on the inner fixed-position wrapper (see dash_app.py
            // layout), not this outer div; making this one a flex
            // container too would turn that wrapper into a shrink-to-fit
            // flex item instead of the full-width block it needs to be
            // to center correctly.
            spinner.style.display = "block";
            // Safety net only -- if build_company_panel/
            // build_politician_panel ever errors out server-side, that
            // panel's children never arrive, and without this the
            // spinner would otherwise sit there forever.
            setTimeout(function () {
                if (spinner.style.display !== "none") spinner.style.display = "none";
            }, 8000);
        }
        window.__visitedViews.add(view);

        // Each tracker keeps its own scroll position: all three panels
        // share the one window scroll, so without this a switch landed at
        // whatever depth the previous tab was scrolled to. Save the
        // outgoing panel's position, then (once Dash has applied the
        // display swap below) return to the incoming one's -- the top on a
        // first visit. Re-clicking the open tab leaves the scroll alone.
        window.__viewScroll = window.__viewScroll || {};
        const panelIds = {manager: "manager-panel", politician: "politician-panel", company: "company-panel",
                          portfolio: "portfolio-panel"};
        const current = Object.keys(panelIds).find(function (v) {
            const el = document.getElementById(panelIds[v]);
            return el && el.style.display !== "none";
        });
        if (current && current !== view) {
            window.__viewScroll[current] = window.scrollY;
            const target = window.__viewScroll[view] || 0;
            requestAnimationFrame(function () {
                requestAnimationFrame(function () { window.scrollTo(0, target); });
            });
        }

        const rowStyle = (active) => ({
            display: "flex", alignItems: "center", gap: "10px", padding: "9px 10px",
            borderRadius: "7px", cursor: "pointer", fontSize: "14px", fontWeight: "500",
            backgroundColor: active ? "var(--pill-active)" : "transparent",
            color: active ? "var(--text)" : "var(--body-text)",
        });
        const dotStyle = (active) => ({
            width: "6px", height: "6px", borderRadius: "50%", flex: "0 0 auto",
            backgroundColor: active ? "var(--accent)" : "var(--border)",
        });
        return [
            view,
            {display: view === "company" ? "block" : "none"},
            {display: view === "manager" ? "block" : "none"},
            {display: view === "politician" ? "block" : "none"},
            {display: "none"},
            rowStyle(view === "manager"), dotStyle(view === "manager"),
            rowStyle(view === "politician"), dotStyle(view === "politician"),
            rowStyle(view === "company"), dotStyle(view === "company"),
        ];
    }
    """,
    Output("active-view", "data"),
    Output("company-panel", "style"),
    Output("manager-panel", "style"),
    Output("politician-panel", "style"),
    Output("portfolio-panel", "style"),
    Output("nav-managers", "style"),
    Output("nav-managers-dot", "style"),
    Output("nav-congress", "style"),
    Output("nav-congress-dot", "style"),
    Output("nav-companies", "style"),
    Output("nav-companies-dot", "style"),
    Input("nav-managers", "n_clicks"),
    Input("nav-congress", "n_clicks"),
    Input("nav-companies", "n_clicks"),
)

# Hides panel-switch-spinner the moment a lazily-built panel's real
# content actually lands, rather than guessing at a fixed delay (see the
# nav callback above). Fires at most once per panel per session --
# build_company_panel/build_politician_panel (dash_app.py) never update
# "children" again after the first time, since their own State guard
# skips rebuilding on every later visit.
app.clientside_callback(
    """
    function(companyChildren, politicianChildren) {
        const spinner = document.getElementById("panel-switch-spinner");
        if (spinner) spinner.style.display = "none";
        return window.dash_clientside.no_update;
    }
    """,
    Output("panel-switch-spinner", "title"),
    Input("company-panel", "children"),
    Input("politician-panel", "children"),
    prevent_initial_call=True,
)

# Scrolls down to the relevant "Look Up a ..." section whenever a stock,
# manager or member is picked from elsewhere -- a top-search-bar result, a
# ticker or manager link on the Managers tab, a mover row, a Recent
# Trades/Leaderboard row -- on desktop and mobile alike (otherwise the page
# lands at the top of the tab, with what was just loaded out of view below
# the Top Buys/movers/Recent Trades cards). scroll-to-lookup-trigger (set by
# select_global_search_result and select_member_from_summary, never by a
# plain sidebar nav click) is also an Input here rather than just a State
# so the two panel-children Inputs' "catch-up" firings -- for a company/
# politician picked before its panel has ever been built -- see its
# current value too; no self-reference risk since this callback's Output
# is a dummy sink, never the trigger store itself (see the "nonexistent
# object" Output-validation notes above on why that pairing is avoided
# elsewhere in this file).
app.clientside_callback(
    """
    function(trigger, _companyChildren, _politicianChildren, isMobile) {
        if (!trigger) return window.dash_clientside.no_update;
        const targetId = {
            // Desktop lands on the section heading; mobile skips straight
            // to the search row below it to save a screen of scrolling.
            company: isMobile ? "ticker-search-row" : "lookup-stock-heading",
            politician: "lookup-member-heading",
            manager: "lookup-manager-heading",
        }[trigger];
        const el = targetId ? document.getElementById(targetId) : null;
        if (!el) return window.dash_clientside.no_update;
        el.scrollIntoView({behavior: "smooth", block: "start"});
        // Content above the target is often still loading at this point
        // (the Top Gainers/Losers lists grow from a spinner to ~480px), which
        // pushed the target back down out of view after the scroll. Keep it
        // aligned while the page settles -- for a few seconds at most, and
        // never once the user scrolls/taps/types themselves.
        let userMoved = false;
        const stop = () => { userMoved = true; };
        ["wheel", "touchstart", "keydown", "mousedown"].forEach(
            (evt) => window.addEventListener(evt, stop, {once: true, passive: true}));
        const watched = document.getElementById("main-content") || document.body;
        const realign = new ResizeObserver(() => {
            if (userMoved) return;
            if (Math.abs(el.getBoundingClientRect().top) > 4) el.scrollIntoView({block: "start"});
        });
        realign.observe(watched);
        setTimeout(() => {
            realign.disconnect();
            ["wheel", "touchstart", "keydown", "mousedown"].forEach((evt) => window.removeEventListener(evt, stop));
        }, 4000);
        return "";
    }
    """,
    Output("scroll-to-lookup-sink", "children"),
    Input("scroll-to-lookup-trigger", "data"),
    Input("company-panel", "children"),
    Input("politician-panel", "children"),
    State("viewport-is-mobile", "data"),
    prevent_initial_call=True,
)

# Keeps viewport-is-mobile in sync with the 768px mobile breakpoint (see
# #app-shell in custom.css) -- sets it once on load and again on every
# resize, so rotating a phone or resizing a browser window across the
# breakpoint is picked up without a refresh.
app.clientside_callback(
    """
    function() {
        function checkMobile() {
            window.dash_clientside.set_props("viewport-is-mobile", {data: window.innerWidth <= 768});
        }
        if (!window.__mobileResizeBound) {
            window.__mobileResizeBound = true;
            window.addEventListener("resize", checkMobile);
        }
        return window.innerWidth <= 768;
    }
    """,
    Output("viewport-is-mobile", "data"),
    Input("page-load-trigger", "data"),
)

# Debounces the sidebar search box the same way manager-search-debounced
# (further below) does for the manager tracker's own search -- waits for a
# pause in typing before hitting the three search functions below, rather
# than on every keystroke.
app.clientside_callback(
    """
    function(value) {
        if (window.__globalSearchTimer) {
            clearTimeout(window.__globalSearchTimer);
        }
        window.__globalSearchTimer = setTimeout(function() {
            window.dash_clientside.set_props("global-search-debounced", {data: value});
        }, 250);
        return window.dash_clientside.no_update;
    }
    """,
    Output("global-search-debounced", "data"),
    Input("global-search-input", "value"),
)

_GLOBAL_SEARCH_SECTION_LABEL_STYLE = {
    "fontSize": "11px", "letterSpacing": "0.06em", "textTransform": "uppercase",
    "color": "var(--body-text)", "padding": "8px 12px 4px",
}


# See update_global_search_suggestions. The pool's threads start on first
# submit, not at import (gunicorn would fork past them otherwise).
_GLOBAL_SEARCH_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="global-search")
_GLOBAL_SEARCH_MANAGER_BUDGET_S = 1.0


def _global_search_section(label, buttons):
    return [html.Div(label, style=_GLOBAL_SEARCH_SECTION_LABEL_STYLE)] + buttons


@app.callback(
    Output("global-search-suggestions", "children"),
    Input("global-search-debounced", "data"),
    prevent_initial_call=True,
)
def update_global_search_suggestions(query):
    if not query or len(query.strip()) < 2:
        return None

    # search_managers answers from the local directory instantly, but a
    # query no manager's name contains -- most ticker searches ("nvda") --
    # falls through to two live SEC requests, 1.5-10s together. That runs
    # alongside the other lookups and gets _GLOBAL_SEARCH_MANAGER_BUDGET_S
    # at most: past that the dropdown shows without managers instead of
    # waiting, and the request finishes in the background, where
    # search_managers disk-caches it for the next time that query is typed.
    started = time.monotonic()
    managers_future = _GLOBAL_SEARCH_POOL.submit(search_managers, query, _session, 5)

    # Each source fails independently -- a transient SEC hiccup on one
    # shouldn't blank out matches from the other two.
    companies = []
    try:
        companies = search_companies(query, load_ticker_map(_session), limit=5)
    except requests.RequestException:
        pass
    members = _search_all_members(query, limit=5)
    if companies:
        _prefetch_fund_names(companies)
    # A shorter wait when there's already something to show: a manager the
    # live search finds for a query that matched a ticker/politician is
    # rarely what was meant, while a query nothing else matched may be a
    # manager under a different registered name (see search_managers).
    budget = _GLOBAL_SEARCH_MANAGER_BUDGET_S if not (companies or members) else 0.3
    managers = []
    try:
        managers = managers_future.result(timeout=max(0.0, budget - (time.monotonic() - started)))
    except (concurrent.futures.TimeoutError, requests.RequestException):
        pass

    if not companies and not managers and not members:
        return html.Div("No matches.", style={**_SUGGESTIONS_CARD_STYLE, "padding": "10px 12px",
                                                 "fontSize": "13px", "color": "var(--body-text)"})

    sections = []
    if companies:
        sections += _global_search_section("Companies", [
            html.Button(
                [html.Span(c["ticker"], style={"fontWeight": "700", "marginRight": "8px"}),
                 html.Span(_display_title(c), style={"color": "var(--body-text)"})],
                id={"type": "global-search-company", "ticker": c["ticker"]},
                n_clicks=0, style=_SUGGESTION_ROW_STYLE,
            )
            for c in companies
        ])
    if managers:
        sections += _global_search_section("Managers", [
            html.Button(m["name"], id={"type": "global-search-manager", "name": m["name"]},
                        n_clicks=0, style=_SUGGESTION_ROW_STYLE)
            for m in managers
        ])
    if members:
        sections += _global_search_section("Politicians", [
            html.Button(
                f"{c['display']} ({c['state_dst']})" if c["state_dst"]
                else f"{c['display']} (President)" if c["chamber"] == "president" else c["display"],
                id={"type": "global-search-member", "chamber": c["chamber"], "last": c["last"],
                    "first": c["first"]},
                n_clicks=0, style=_SUGGESTION_ROW_STYLE,
            )
            for c in members
        ])
    return html.Div(sections, style=_SUGGESTIONS_CARD_STYLE)


# Jumps to the right tracker and loads the picked result, from anywhere in
# the app. Rather than duplicating each tracker's own lookup/render logic
# here, this leans on the exact mechanism each already listens on:
# company/manager lookups trigger off n_submit (bumped here the same way a
# real Enter keypress would), and the politician dropdown's generate_
# politician already triggers directly off politician-input's value --
# Dash re-fires an Input-owning callback on any change to that prop
# regardless of whether a person or another callback's Output produced it.
@app.callback(
    Output("active-view", "data", allow_duplicate=True),
    Output("company-panel", "style", allow_duplicate=True),
    Output("manager-panel", "style", allow_duplicate=True),
    Output("politician-panel", "style", allow_duplicate=True),
    Output("portfolio-panel", "style", allow_duplicate=True),
    Output("nav-managers", "style", allow_duplicate=True),
    Output("nav-managers-dot", "style", allow_duplicate=True),
    Output("nav-congress", "style", allow_duplicate=True),
    Output("nav-congress-dot", "style", allow_duplicate=True),
    Output("nav-companies", "style", allow_duplicate=True),
    Output("nav-companies-dot", "style", allow_duplicate=True),
    Output("manager-input", "value", allow_duplicate=True),
    Output("manager-input", "n_submit"),
    Output("pending-member-selection", "data", allow_duplicate=True),
    Output("pending-company-selection", "data", allow_duplicate=True),
    Output("global-search-input", "value", allow_duplicate=True),
    Output("global-search-suggestions", "children", allow_duplicate=True),
    Output("scroll-to-lookup-trigger", "data", allow_duplicate=True),
    Output("all-positions-table", "active_cell", allow_duplicate=True),
    Output("all-positions-table", "selected_cells", allow_duplicate=True),
    Input({"type": "global-search-company", "ticker": ALL}, "n_clicks"),
    Input({"type": "global-search-manager", "name": ALL}, "n_clicks"),
    Input({"type": "global-search-member", "chamber": ALL, "last": ALL, "first": ALL}, "n_clicks"),
    # A clickable security name in Top Buys/Sells (manager-
    # holding-link) or All Equity Positions (all-positions-table's
    # active_cell) also jumps to the Public Company Tracker -- same
    # "view" dispatch below, just two more ways to reach the "company"
    # branch, both entirely inside the always-eager Manager panel so
    # neither needs the pending-store indirection the other two do.
    Input({"type": "manager-holding-link", "ticker": ALL}, "n_clicks"),
    # A ticker in a Highlights or Top Buys card (HTML, not components --
    # see _cards_block -- so custom.js reports the click here).
    Input("hl-link-click", "data"),
    Input("all-positions-table", "active_cell"),
    # A sidebar watchlist row. Manager rows only switch the view here --
    # select_manager_candidate loads them by CIK (see _WATCHLIST_RECENT_DAYS's notes).
    Input({"type": "watchlist-item", "kind": ALL, "key": ALL}, "n_clicks"),
    # A ticker, fund or member link in the Portfolio view -- same kind/key
    # meanings as a watchlist row.
    Input({"type": "pf-link", "kind": ALL, "key": ALL, "idx": ALL}, "n_clicks"),
    State("manager-input", "n_submit"),
    State("all-positions-table", "data"),
    prevent_initial_call=True,
)
def select_global_search_result(company_clicks, manager_clicks, member_clicks, holding_clicks,
                                 card_click, active_cell, _watchlist_clicks, _pf_link_clicks, manager_n_submit,
                                 all_positions_data):
    # IMPORTANT: this callback must never declare company-input,
    # politician-chamber-tabs, or politician-input as Outputs, even
    # conditionally returning no_update for them -- all three live
    # inside a lazily-built panel that may not exist yet (see
    # build_company_panel/build_politician_panel), and merely
    # *declaring* an Output to a component that doesn't currently exist
    # silently discards this callback's ENTIRE response, including
    # every OTHER Output (confirmed: active-view/company-panel.style
    # never applied either, every time this was tried, even though
    # neither of those two is ever actually missing). Company/politician
    # selections are routed through the pending-* stores exclusively
    # instead -- apply_pending_company_selection/
    # apply_pending_politician_selection (below) are separate callbacks
    # whose own Inputs (the pending store itself, and the panel's
    # children) mean each of their invocations is evaluated
    # independently: one firing before the panel exists can fail
    # harmlessly without blocking the later one that fires once it does.
    triggered = ctx.triggered_id
    manager_value = manager_submit = no_update
    pending_selection = pending_company_selection = no_update

    if triggered == "all-positions-table":
        if not active_cell or active_cell.get("column_id") != "issuer":
            raise PreventUpdate
        row = (all_positions_data or [])[active_cell["row"]]
        ticker = row.get("resolved_ticker")
        if not ticker:
            raise PreventUpdate
        view = "company"
        pending_company_selection = ticker
    elif triggered == "hl-link-click":
        # A fund's name is select_manager_candidate's; only tickers here.
        if not card_click or card_click.get("kind") != "company" or not card_click.get("key"):
            raise PreventUpdate
        view = "company"
        pending_company_selection = card_click["key"]
    elif isinstance(triggered, dict) and triggered["type"] == "manager-holding-link":
        if not any(holding_clicks or []):
            raise PreventUpdate  # fires with all-zero clicks whenever the list re-renders
        view = "company"
        pending_company_selection = triggered["ticker"]
    elif isinstance(triggered, dict) and triggered["type"] in ("watchlist-item", "pf-link"):
        if not ctx.triggered[0]["value"]:
            raise PreventUpdate  # fires with all-zero clicks whenever the watchlist re-renders
        view = triggered["kind"]
        if view == "company":
            pending_company_selection = triggered["key"]
        elif view == "politician":
            pending_selection = triggered["key"]
    else:
        if not any(company_clicks or []) and not any(manager_clicks or []) and not any(member_clicks or []):
            raise PreventUpdate  # fires with all-zero clicks whenever the suggestion list re-renders
        kind = triggered["type"]
        if kind == "global-search-company":
            view = "company"
            pending_company_selection = triggered["ticker"]
        elif kind == "global-search-manager":
            view = "manager"
            # Manager is _DEFAULT_VIEW and always built eagerly, so no
            # not-built-yet case to guard against -- safe to write directly.
            manager_value = triggered["name"]
            manager_submit = (manager_n_submit or 0) + 1
        else:
            view = "politician"
            chamber = triggered["chamber"]
            pending_selection = f"{chamber}|{triggered['last']}|{triggered['first']}"

    return (
        view,
        {"display": "block" if view == "company" else "none"},
        {"display": "block" if view == "manager" else "none"},
        {"display": "block" if view == "politician" else "none"},
        {"display": "none"},
        _sidebar_nav_row_style(view == "manager"), _sidebar_nav_dot_style(view == "manager"),
        _sidebar_nav_row_style(view == "politician"), _sidebar_nav_dot_style(view == "politician"),
        _sidebar_nav_row_style(view == "company"), _sidebar_nav_dot_style(view == "company"),
        manager_value, manager_submit, pending_selection, pending_company_selection, "", None,
        view, None, [],
    )


# Applies a pending company selection (see select_global_search_result
# above) to company-input. Two Inputs, each independently evaluated by
# Dash as its own invocation -- not one callback that has to get the
# timing right:
#   - pending-company-selection changing covers the "Companies panel
#     already existed" case: company-input already exists, this applies
#     immediately.
#   - company-panel.children changing covers the "panel didn't exist
#     yet" case: fires once build_company_panel (above) delivers the
#     panel for the first time, by which point company-input exists too.
# A firing that lands before company-input exists (pending-company-
# selection changing while the panel is still unbuilt) fails harmlessly
# on its own -- it does not block or poison the other, later invocation
# that succeeds once the panel actually exists.
#
# suppress-next-suggestions, same as select_mover: without it, the value
# change re-renders company-suggestions, which re-triggers
# resolve_ticker_fast (it listens on those suggestion buttons) while the
# n_submit-triggered call is still in flight -- Dash then drops that
# in-flight result in favor of the re-render's no-op call, and the price
# chart/header stay on the previous ticker (easy to hit flipping between
# watchlist stocks).
@app.callback(
    Output("company-input", "value", allow_duplicate=True),
    Output("company-input", "n_submit", allow_duplicate=True),
    Output("suppress-next-suggestions", "data", allow_duplicate=True),
    Input("pending-company-selection", "data"),
    Input("company-panel", "children"),
    State("company-input", "n_submit"),
    State("company-input", "value"),
    prevent_initial_call=True,
)
def apply_pending_company_selection(pending_ticker, _panel_children, current_n_submit, current_value):
    if not pending_ticker:
        raise PreventUpdate
    # The panel was just built with this ticker, so it's loading already.
    if ("company-panel.children" in ctx.triggered_prop_ids and not current_n_submit
            and pending_ticker == current_value):
        raise PreventUpdate
    # Only suppress on an actual value change -- see select_mover.
    return pending_ticker, (current_n_submit or 0) + 1, pending_ticker != current_value


# Same two-Input/independent-invocation reasoning as
# apply_pending_company_selection above, for politician-chamber-tabs/
# politician-input -- now the sole place that applies a pending
# politician selection (select_global_search_result no longer writes to
# either directly at all, for the same reason it no longer does for
# company-input).
#
# Does NOT also clear pending-member-selection itself in the same-chamber
# branch, unlike an earlier version of this callback -- Output and Input
# both on pending-member-selection.data, on the very same callback, was
# itself enough to trigger the "nonexistent object" failure on this
# callback's OTHER Outputs (politician-chamber-tabs/politician-input),
# confirmed by removing just that one Output and seeing the error
# disappear entirely. clear_pending_politician_selection below clears it
# instead, from a separate callback with no such self-reference.
@app.callback(
    Output("politician-chamber-tabs", "value", allow_duplicate=True),
    Output("politician-input", "value", allow_duplicate=True),
    Input("pending-member-selection", "data"),
    Input("politician-panel", "children"),
    State("politician-chamber-tabs", "value"),
    prevent_initial_call=True,
)
def apply_pending_politician_selection(pending, _panel_children, current_chamber):
    if not pending:
        raise PreventUpdate
    chamber = pending.split("|", 1)[0]
    if chamber == current_chamber:
        return no_update, pending
    return chamber, no_update


# Clears pending-member-selection once it's actually been consumed --
# split out from apply_pending_politician_selection above specifically
# to avoid that self-reference (see its comment). politician-input only
# gets set, from anywhere in the app, as a *result* of a pending
# selection being applied (by this callback's sibling above, or by
# update_politician_roster, both for the already-open-panel case and
# this one together covering every path) -- so reacting to it changing
# is a reliable "a selection was just consumed" signal, not just a
# proxy for it; a plain, direct user pick from the dropdown re-fires
# the same lookup regardless of whether this also clears an
# already-empty store.
@app.callback(
    Output("pending-member-selection", "data", allow_duplicate=True),
    Input("politician-input", "value"),
    prevent_initial_call=True,
)
def clear_pending_politician_selection(_value):
    return None


# Per-visitor sidebar account area, and -- when logged in -- replaces the
# browser's watchlist copy with the account's saved list. Right after a
# login/signup (accounts.MERGE_LOCAL_WATCHLIST_KEY), whatever this browser
# had saved while logged out is folded into the account first, once.
@app.callback(
    Output("sidebar-account", "children"),
    Output("top-account-bar", "children"),
    Output("mobile-account-bar", "children"),
    Output("watchlist-store", "data", allow_duplicate=True),
    Output("portfolios-store", "data", allow_duplicate=True),
    Input("page-load-trigger", "data"),
    State("watchlist-store", "data"),
    State("portfolios-store", "data"),
    prevent_initial_call="initial_duplicate",
)
def sync_account_on_load(_trigger, local_items, local_portfolios):
    if not accounts.current_user.is_authenticated:
        return _render_account_area(), _render_top_account_bar(), _render_top_account_bar(), no_update, no_update
    user_id = accounts.current_user.id
    items = accounts.load_watchlist(user_id)
    portfolios = accounts.load_portfolios(user_id)
    if flask.session.pop(accounts.MERGE_LOCAL_WATCHLIST_KEY, False):
        saved = {(i["kind"], str(i["key"])) for i in items}
        items = accounts.save_watchlist(
            user_id, items + [i for i in local_items or []
                              if isinstance(i, dict) and (i.get("kind"), str(i.get("key"))) not in saved])
        # Portfolios made in this browser before logging in join the account's.
        saved_ids = {p["id"] for p in portfolios}
        portfolios = accounts.save_portfolios(
            user_id, portfolios + [p for p in accounts.clean_portfolios(local_portfolios) if p["id"] not in saved_ids])
    return _render_account_area(), _render_top_account_bar(), _render_top_account_bar(), items, portfolios


# Watchlist (see the notes above _WATCHLIST_RECENT_DAYS). Fires on page load too, once
# watchlist-store has re-hydrated from localStorage.
@app.callback(
    Output("sidebar-watchlist-list", "children"),
    Output("watchlist-mobile-count", "children"),
    Input("watchlist-store", "data"),
)
def render_watchlist(items):
    return _render_watchlist_rows(items), (str(len(items)) if items else "")


def _watchlist_metric(kind, key, day_changes, filing_dates, trade_counts):
    if kind == "company":
        pct = day_changes.get(str(key).upper())
        if pct is None:
            return "—"
        pct = round(pct, 1)
        if pct == 0:  # no "-0.0%" in red for a move that rounds to nothing
            return "0.0%"
        return html.Span(f"{pct:+.1f}%", style={"color": "var(--up)" if pct > 0 else "var(--down)"})
    if kind == "manager":
        filed = filing_dates.get(key)
        try:
            recent = filed and date.fromisoformat(filed) >= date.today() - timedelta(days=_WATCHLIST_RECENT_DAYS)
        except ValueError:
            recent = False
        return "new filing" if recent else ""
    count = trade_counts.get(key)
    # "new", so 0 reads as "nothing recent" rather than "never traded".
    return "" if count is None else f"{count} new trade{'' if count == 1 else 's'}"


# Fills each watchlist row's right-hand status after the rows render (so the
# list itself shows instantly) and again every 5 minutes. All three lookups
# are cached underneath (stock_price / thirteenf / the congress snapshot),
# so re-renders are cheap after the first.
@app.callback(
    Output({"type": "watchlist-metric", "kind": ALL, "key": ALL}, "children"),
    Input("sidebar-watchlist-list", "children"),
    Input("watchlist-refresh", "n_intervals"),
)
def update_watchlist_metrics(_rows, _n_intervals):
    ids = [o["id"] for o in ctx.outputs_list]
    if not ids:
        return []
    tickers = [i["key"] for i in ids if i["kind"] == "company"]
    ciks = [i["key"] for i in ids if i["kind"] == "manager"]

    def filing_date(cik):
        try:
            return cik, latest_13f_filing_date(cik, session=_session)
        except (requests.RequestException, ValueError, ET_ParseError):
            return cik, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        day_changes_future = pool.submit(fetch_day_change_pcts, tickers) if tickers else None
        filing_dates = dict(pool.map(filing_date, ciks))
        day_changes = day_changes_future.result() if day_changes_future else {}

    trade_counts = {}
    for i in ids:
        if i["kind"] == "politician":
            try:
                trade_counts[i["key"]] = count_recent_member_trades(i["key"], days=_WATCHLIST_RECENT_DAYS)
            except (OSError, json.JSONDecodeError):
                trade_counts[i["key"]] = None
    return [_watchlist_metric(i["kind"], i["key"], day_changes, filing_dates, trade_counts) for i in ids]


# Phone-only: opens/closes the watchlist under the search bar. Clientside
# since it's pure show/hide -- no reason for a server round trip. Starts
# collapsed on every page load so the list doesn't push the page down.
app.clientside_callback(
    """
    function(n_clicks, className) {
        if (!n_clicks) {
            return [window.dash_clientside.no_update, window.dash_clientside.no_update];
        }
        var expanded = (className || "").split(" ").indexOf("expanded") === -1;
        return [expanded ? "expanded" : "", expanded ? "true" : "false"];
    }
    """,
    Output("sidebar-watchlist-section", "className"),
    Output("watchlist-mobile-toggle", "aria-expanded"),
    Input("watchlist-mobile-toggle", "n_clicks"),
    State("sidebar-watchlist-section", "className"),
)


@app.callback(
    Output("watchlist-store", "data", allow_duplicate=True),
    Input({"type": "watchlist-remove", "kind": ALL, "key": ALL}, "n_clicks"),
    State("watchlist-store", "data"),
    prevent_initial_call=True,
)
def remove_watchlist_item(_clicks, items):
    if not ctx.triggered[0]["value"]:
        raise PreventUpdate  # fires with all-zero clicks whenever the watchlist re-renders
    kind, key = ctx.triggered_id["kind"], ctx.triggered_id["key"]
    return _commit_watchlist([i for i in _watchlist_base(items) if not (i["kind"] == kind and i["key"] == key)])


# One add/remove toggle per tracker rather than one shared callback: the
# Companies and Politicians panels are built lazily, and a callback whose
# Inputs/States span panels that don't all exist yet never fires (see
# select_global_search_result's comment). Each toggle acts on whatever
# that tracker currently has loaded, not the raw search-box text. (The
# Companies tab's lives in its "+ Add to list" menu -- see add_to_list.)
@app.callback(
    Output("watchlist-store", "data", allow_duplicate=True),
    Input("watchlist-add-manager", "n_clicks"),
    State("manager-positions-meta", "data"),
    State("watchlist-store", "data"),
    prevent_initial_call=True,
)
def toggle_watchlist_manager(n_clicks, meta, items):
    if not n_clicks or not meta:
        raise PreventUpdate
    return _commit_watchlist(_toggle_watchlist_item(_watchlist_base(items), "manager", meta["cik"], meta["name"]))


@app.callback(
    Output("watchlist-store", "data", allow_duplicate=True),
    Input("watchlist-add-politician", "n_clicks"),
    State("politician-input", "value"),
    State("politician-input", "options"),
    State("watchlist-store", "data"),
    prevent_initial_call=True,
)
def toggle_watchlist_politician(n_clicks, member_key, options, items):
    if not n_clicks or not member_key:
        raise PreventUpdate
    label = next((o["label"] for o in options or [] if o["value"] == member_key), None)
    if label is None:
        _, last, first = member_key.split("|", 2)
        label = f"{first} {last}".strip()
    return _commit_watchlist(_toggle_watchlist_item(_watchlist_base(items), "politician", member_key, label))


@app.callback(
    Output("watchlist-add-manager", "children"),
    Output("watchlist-add-manager", "style"),
    Input("manager-positions-meta", "data"),
    Input("watchlist-store", "data"),
)
def sync_watchlist_manager_button(meta, items):
    return _watchlist_add_button_state(items, "manager", (meta or {}).get("cik"))


@app.callback(
    Output("watchlist-add-politician", "children"),
    Output("watchlist-add-politician", "style"),
    Input("politician-input", "value"),
    Input("watchlist-store", "data"),
)
def sync_watchlist_politician_button(member_key, items):
    return _watchlist_add_button_state(items, "politician", member_key)


# Flips theme-store's persisted value on a click. Guarded on n_clicks so
# the initial call Dash fires for every clientside callback on page load
# doesn't itself toggle away from whatever was just read out of
# localStorage before the visitor has clicked anything.
app.clientside_callback(
    """
    function(n_clicks, current) {
        if (!n_clicks) {
            return window.dash_clientside.no_update;
        }
        return current === "light" ? "dark" : "light";
    }
    """,
    Output("theme-store", "data"),
    Input("theme-toggle-btn", "n_clicks"),
    State("theme-store", "data"),
)

# Applies theme-store's value -- data-theme on <html>, which every
# var(--...)-based Python style in this file follows live via the CSS
# variables in assets/custom.css -- and updates the toggle's own label.
# Fires on theme-store itself rather than the button, so a persisted
# "light" choice from a previous visit takes effect on page load too,
# not just after a click.
app.clientside_callback(
    """
    function(theme) {
        var t = theme || "dark";
        document.documentElement.setAttribute("data-theme", t);
        return t === "light" ? "☀️ Light" : "🌙 Dark";
    }
    """,
    Output("theme-toggle-btn", "children"),
    Input("theme-store", "data"),
)


def _tab_visibility_styles(mode):
    """(growth, income, balance, cashflow, holdings, dcf-wrap, financials-
    header, view-tabs parent, no-financials-msg) styles.
    "operating": financials tabs + DCF, for a normal 10-K filer.
    "fund": Top Holdings only -- a fund has no operating cash flows of
    its own to project, so the DCF valuation panel is hidden outright
    rather than just left showing meaningless (all-None) inputs.
    "price_only": neither -- a filer with zero us-gaap XBRL facts (e.g.
    a foreign private issuer on Form 20-F, see NoXbrlFactsError) has
    nothing to drive the financials tables or the DCF with, but its
    price history is completely independent of SEC XBRL and still
    shows (see _run_company_lookup). The Financials header/tab bar are
    hidden outright here too (not just each individual tab, which alone
    still left the Growth Rates tab's own empty table on screen with no
    explanation) in favor of no-financials-msg's plain text."""
    financials_style = _NAV_TAB_STYLE if mode == "operating" else _NAV_TAB_HIDDEN_STYLE
    holdings_style = _NAV_TAB_STYLE if mode == "fund" else _NAV_TAB_HIDDEN_STYLE
    dcf_wrap_style = {"display": "block"} if mode == "operating" else {"display": "none"}
    header_style = _FINANCIALS_HEADER_HIDDEN_STYLE if mode == "price_only" else _FINANCIALS_HEADER_STYLE
    # parent_style, not style: dcc.Tabs' own style only covers the tab bar,
    # while the selected tab's content (the Growth Rates table) renders in
    # a separate wrapper -- hiding just the bar left that empty table on
    # screen. parent_style wraps both.
    tabs_style = {"display": "none"} if mode == "price_only" else {}
    no_financials_style = _NO_FINANCIALS_MSG_VISIBLE_STYLE if mode == "price_only" else _NO_FINANCIALS_MSG_STYLE
    return (financials_style, financials_style, financials_style, financials_style,
            holdings_style, dcf_wrap_style, header_style, tabs_style, no_financials_style)


def _empty_company_outputs(status, view_tab="growth", mode="operating"):
    return ([], status, None, True, [], EMPTY_COLS, [], EMPTY_COLS, [], EMPTY_COLS,
            [], HOLDINGS_COLUMNS, view_tab, *_tab_visibility_styles(mode), None)


def _line_value(line_items, label, periods):
    """Most recent non-null value for `label` across `periods` (which are
    in chronological order, so scanning in reverse prefers a trailing
    MRQ/TTM column over the last full fiscal year when both exist)."""
    row = dict(line_items).get(label, {})
    for period in reversed(periods):
        v = row.get(period)
        if v is not None:
            return v
    return None


def _dcf_defaults(ticker, title, rows, is_periods, is_line_items, bs_periods, bs_line_items,
                   cf_periods, cf_line_items):
    """Best-effort starting point for the DCF inputs, derived from data
    already fetched for the financial statements above (no extra SEC
    calls) plus one lightweight price lookup. Any piece that isn't
    determinable is left None -- _run_dcf treats missing required inputs
    as "not ready yet" rather than guessing, but Net Debt/shares/price are
    fine to leave blank for the user to fill in.

    Also carries 'ticker'/'title' (for the summary banner) and
    'historical'/'base_revenue' (for the Revenue-vs-FCF chart) -- these
    aren't user-editable DCF inputs, so they don't correspond to any
    _DCF_INPUT_FIELDS entry, but ride along in the same defaults payload
    since they're derived from the exact same fetch.
    """
    cf_by_label = dict(cf_line_items)
    fcf_row = cf_by_label.get("Free Cash Flow", {})
    historical = [
        {
            "year": r["end"][:4],
            "revenue_m": r.get("revenue_m"),
            "fcf_m": (fcf_row[r["end"]] / 1e6) if fcf_row.get(r["end"]) is not None else None,
        }
        for r in rows
    ]
    base_revenue_m = rows[-1]["revenue_m"] if rows else None

    cash = _line_value(bs_line_items, "Cash & Equivalents", bs_periods)
    debt = _line_value(bs_line_items, "Total Debt", bs_periods)
    net_debt_m = None
    if cash is not None or debt is not None:
        net_debt_m = ((debt or 0) - (cash or 0)) / 1e6

    fcf = _line_value(cf_line_items, "Free Cash Flow", cf_periods)
    base_fcf_m = (fcf / 1e6) if fcf is not None else None

    # Net Income / Diluted EPS (same period for both, not independently
    # "most recent") backs out a diluted weighted-average share count --
    # no share-count XBRL tag is fetched anywhere else in this app.
    shares_out_m = None
    ni_row = dict(is_line_items).get("Net Income", {})
    eps_row = dict(is_line_items).get("Diluted EPS", {})
    for period in reversed(is_periods):
        ni, eps = ni_row.get(period), eps_row.get(period)
        if ni is not None and eps:
            shares_out_m = (ni / eps) / 1e6
            break

    # r["revenue_growth"] is a raw fraction (0.10 for 10%), like every
    # other growth figure in `rows` -- see _pct, which is what multiplies
    # by 100 for display in the Growth Rates table.
    growth_vals = [r["revenue_growth"] * 100 for r in rows if r.get("revenue_growth") is not None]
    growth_rate = round(sum(growth_vals) / len(growth_vals), 1) if growth_vals else 8.0
    growth_rate = max(0.0, min(30.0, growth_rate))

    current_price = None
    try:
        price_df = fetch_price_history(ticker, "5D")
        if not price_df.empty:
            current_price = float(price_df["Close"].iloc[-1])
    except Exception:
        pass

    return {
        "base_fcf": round(base_fcf_m, 1) if base_fcf_m is not None else None,
        "growth_rate": growth_rate,
        "terminal_growth": 2.5,
        "discount_rate": 9.0,
        "years": 5,
        "net_debt": round(net_debt_m, 1) if net_debt_m is not None else None,
        "shares_out": round(shares_out_m, 1) if shares_out_m is not None else None,
        "current_price": round(current_price, 2) if current_price is not None else None,
        "ticker": ticker,
        "title": title,
        "historical": historical,
        "base_revenue": base_revenue_m,
    }


def _run_company_lookup(query, years):
    """Fetch growth rows + all three statements for one company query.
    Returns (outputs, candidates): outputs matches the generate callback's
    Outputs (in order); candidates is None unless `query` was ambiguous, in
    which case it's the list of SEC ticker-map dicts to choose from."""
    if not query or not query.strip():
        return _empty_company_outputs("Enter a ticker or company name."), None

    # ETFs/mutual funds are registered investment companies, not operating
    # companies -- they don't file 10-Ks/XBRL facts, so fetch_growth_data
    # below would just fail company-by-company. Resolve the query once up
    # front so funds can be routed to the holdings lookup instead.
    try:
        company = resolve_company(query, load_ticker_map(_session))
    except CompanyLookupError as e:
        return _empty_company_outputs(str(e)), (e.candidates or None)
    except requests.RequestException as e:
        return _empty_company_outputs(f"Network error talking to SEC EDGAR: {e}"), None
    if company.get("is_fund"):
        return _run_etf_lookup(company["ticker"]), None

    try:
        financials = fetch_financials(query, years=years, session=_session)
    except CompanyLookupError as e:
        return _empty_company_outputs(str(e)), (e.candidates or None)
    except CompanyDataError as e:
        # No XBRL facts at all can also mean an exchange-traded trust that
        # SEC's ticker map lists as an ordinary company (SPY, DIA, ...)
        # rather than a fund, so it never got is_fund above -- if Yahoo has
        # a holdings breakdown for it, show the same fund view QQQ/VOO get.
        # A commodity trust like GLD, or a foreign filer like TSM, has none
        # and falls through to price-only below.
        if isinstance(e, NoXbrlFactsError):
            try:
                holdings_df = fetch_top_holdings(company["ticker"], session=_session)
            except HoldingsDataError:
                holdings_df = None
            if holdings_df is not None:
                return _run_etf_lookup(company["ticker"], title=company["title"], holdings_df=holdings_df), None
        # Whatever the specific reason (no us-gaap facts at all --
        # NoXbrlFactsError, typically a foreign private issuer filing
        # Form 20-F under IFRS like TSM/ASML -- or some us-gaap facts
        # but not enough to build financials from, e.g. a recent IPO
        # without a full fiscal year filed yet), `company` was already
        # resolved above, so its ticker/title are good regardless --
        # price history (stock_price.fetch_price_history) has nothing
        # to do with SEC XBRL, so it still shows even though the
        # financials tables and DCF (both XBRL-driven) can't.
        ticker, title = company["ticker"], company["title"]
        # No status text -- the page header already names the company,
        # and no-financials-msg (see _tab_visibility_styles' "price_only"
        # mode) already explains the missing financials.
        status = ""
        store = {"rows": [], "title": title, "ticker": ticker}
        return ([], status, store, True, [], EMPTY_COLS, [], EMPTY_COLS, [], EMPTY_COLS,
                [], HOLDINGS_COLUMNS, "growth", *_tab_visibility_styles("price_only"), None), None
    except requests.RequestException as e:
        return _empty_company_outputs(f"Network error talking to SEC EDGAR: {e}"), None

    rows, title, ticker = financials["rows"], financials["title"], financials["ticker"]
    # No "Found: ..." line -- the page header already names the company,
    # so status-msg only carries the debt warning (if any).
    status = financials["debt_warning"] or ""

    # Raw periods/line_items are kept (not just the display-formatted
    # records) so _dcf_defaults can read actual numbers out of them below.
    is_data, is_columns = [], EMPTY_COLS
    is_periods, is_line_items = [], []
    if isinstance(financials["income"], CompanyDataError):
        status += f"\nIncome statement unavailable: {financials['income']}"
    else:
        is_periods, is_line_items = financials["income"]
        is_data = financial_table_records(is_periods, is_line_items)
        is_columns = financial_table_columns(is_periods)

    bs_data, bs_columns = [], EMPTY_COLS
    bs_periods, bs_line_items = [], []
    if isinstance(financials["balance"], CompanyDataError):
        status += f"\nBalance sheet unavailable: {financials['balance']}"
    else:
        bs_periods, bs_line_items, mrq_period = financials["balance"]
        bs_data = financial_table_records(bs_periods, bs_line_items)
        bs_columns = financial_table_columns(bs_periods, mrq_period)

    cf_data, cf_columns = [], EMPTY_COLS
    cf_periods, cf_line_items = [], []
    if isinstance(financials["cash_flow"], CompanyDataError):
        status += f"\nCash flow statement unavailable: {financials['cash_flow']}"
    else:
        cf_periods, cf_line_items = financials["cash_flow"]
        cf_data = financial_table_records(cf_periods, cf_line_items)
        cf_columns = financial_table_columns(cf_periods)

    dcf_defaults = _dcf_defaults(ticker, title, rows, is_periods, is_line_items,
                                  bs_periods, bs_line_items, cf_periods, cf_line_items)

    # "kpi" fills the KPI tiles Yahoo can't (see _kpi_values).
    store = {"rows": rows, "title": title, "ticker": ticker, "kpi": financials.get("kpi")}
    outputs = (rows_to_display_records(rows), status, store, False,
               is_data, is_columns, bs_data, bs_columns, cf_data, cf_columns,
               [], HOLDINGS_COLUMNS, "growth", *_tab_visibility_styles("operating"), dcf_defaults)
    return outputs, None


def _fmt_as_of(iso_date):
    try:
        d = date.fromisoformat(iso_date)
    except ValueError:
        return iso_date
    return f"{d:%b} {d.day}, {d.year}"


def _run_etf_lookup(ticker, title=None, holdings_df=None):
    """ETFs/mutual funds don't have 10-K financials or a DCF to compute, so
    this skips the SEC pipeline entirely and shows top holdings instead.
    `title` (the page header name) defaults to the ticker -- SEC's fund
    map has no names; `holdings_df` skips the fetch if the caller already
    has it."""
    if holdings_df is None:
        try:
            holdings_df = fetch_top_holdings(ticker, session=_session)
        except HoldingsDataError as e:
            return _empty_company_outputs(f"{ticker}: {e}", mode="fund")

    # as_of is set only for holdings from an SEC filing (see fund_holdings),
    # which can be months older than Yahoo's.
    as_of = holdings_df.attrs.get("as_of")
    source = f"showing top holdings as of {_fmt_as_of(as_of)}, from the fund's latest SEC filing." if as_of         else "showing top holdings instead."
    status = f"ETF/Fund: financials and DCF valuation aren't available for funds (no 10-K/XBRL data); {source}"
    # Yahoo spells share classes with a dash (BRK-B), SEC filings with a dot.
    yahoo = {r.symbol: r.symbol.upper().replace(".", "-") for r in holdings_df.itertuples() if r.symbol}
    quotes = fetch_quotes(list(yahoo.values())) if yahoo else {}
    holdings_data = []
    for r in holdings_df.itertuples():
        q = quotes.get(yahoo.get(r.symbol)) or {}
        price, day_pct = q.get("price"), q.get("day_pct")
        holdings_data.append({
            "symbol": r.symbol, "name": r.name, "holding_pct": round(r.holding_pct, 2),
            "price": round(price, 2) if price is not None else None,
            "day_pct": round(day_pct, 2) if day_pct is not None else None,
        })
    store = {"rows": [], "title": title or ticker, "ticker": ticker}
    return (
        # download-btn.disabled=False: the holdings table alone is enough
        # for the Excel download (see the download callback below).
        [], status, store, False,
        [], EMPTY_COLS, [], EMPTY_COLS, [], EMPTY_COLS,
        holdings_data, HOLDINGS_COLUMNS, "holdings", *_tab_visibility_styles("fund"), None,
    )


# Process-lifetime, not TTL'd like _ticker_cache -- a fund's name doesn't
# change day to day the way its price/holdings do, so there's no need to
# ever refetch one once we have it.
_fund_name_cache = {}


def _prefetch_fund_names(companies):
    """Warms _fund_name_cache for any not-yet-cached funds in `companies`,
    in parallel. A search full of funds calling fetch_fund_name one at a
    time inside the results list comprehension (see _display_title) was
    visibly slow -- several seconds -- since each is its own yfinance
    round trip; concurrent lookups cut that down to roughly the slowest
    single one instead of their sum. Called once up front, before building
    each suggestion/candidate list, so _display_title's own per-ticker
    calls below are then all cache hits."""
    missing = [c["ticker"] for c in companies if c.get("is_fund") and c["ticker"] not in _fund_name_cache]
    if not missing:
        return
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(missing))) as pool:
        for ticker, name in zip(missing, pool.map(fetch_fund_name, missing)):
            _fund_name_cache[ticker] = name


def _display_title(c):
    """A ticker-map entry's real display title. For an operating company
    that's just its own "title" field; for an ETF/mutual fund, "title" is
    only ever the ticker symbol again (SEC's fund ticker map carries no
    name at all -- see load_ticker_map), so this fetches the real fund
    name via yfinance instead, on first use per ticker, falling back to a
    generic label if yfinance doesn't have one either."""
    if not c.get("is_fund"):
        return c["title"]
    ticker = c["ticker"]
    if ticker not in _fund_name_cache:
        _fund_name_cache[ticker] = fetch_fund_name(ticker)
    return _fund_name_cache[ticker] or "ETF / Fund"


def _render_company_candidates(candidates, query, candidate_type="company-candidate"):
    if not candidates:
        return None
    shown = candidates[:_MAX_CANDIDATES_SHOWN]
    _prefetch_fund_names(shown)
    buttons = [
        html.Button(
            f"{c['ticker']}  {_display_title(c)}",
            id={"type": candidate_type, "ticker": c["ticker"]},
            n_clicks=0,
            style=_CANDIDATE_BTN_STYLE,
        )
        for c in shown
    ]
    note = []
    if len(candidates) > _MAX_CANDIDATES_SHOWN:
        note = [html.P(f"Showing the first {_MAX_CANDIDATES_SHOWN} of {len(candidates)} matches — "
                        "refine your search to narrow it down.",
                        style={"color": "var(--body-text)", "fontSize": "12px"})]
    return html.Div(style={"maxWidth": "520px", "marginTop": "8px"}, children=buttons + note)


@app.callback(
    Output("compare-mode", "data"),
    Input("compare-mode-tabs", "value"),
)
def sync_compare_mode(tab_value):
    # Skips the no-op initial call when the Companies panel mounts (store
    # already False) -- every callback response costs a full dash-renderer
    # pass over the page, which on a phone CPU is a few hundred ms each.
    if ctx.triggered_id is None and tab_value != "compare":
        raise PreventUpdate
    return tab_value == "compare"


@app.callback(
    Output("compare-ticker-wrap", "style"),
    Output("compare-status-wrap", "style"),
    Output("stock-kpi-wrap-2", "style"),
    Output("stock-kpi-label", "style"),
    Output("financials-col-2", "style"),
    Output("valuation-col-2", "style"),
    Output("dcf-company-label", "style"),
    Input("compare-mode", "data"),
)
def render_compare_mode(is_compare):
    if ctx.triggered_id is None and not is_compare:
        raise PreventUpdate  # layout already starts with every compare piece hidden
    ticker_wrap_style = {"position": "relative"} if is_compare else {"position": "relative", "display": "none"}
    status_wrap_style = {} if is_compare else {"display": "none"}
    kpi_wrap_2_style = {"marginTop": "16px"} if is_compare else {"marginTop": "16px", "display": "none"}
    col2_style = {"flex": "1", "minWidth": "0"} if is_compare else {"flex": "1", "minWidth": "0", "display": "none"}
    valuation_2_style = {"marginTop": "40px"} if is_compare else {"marginTop": "40px", "display": "none"}
    # Per-ticker labels over the stacked Valuation panels only matter once
    # there are two of them.
    label_style = _DCF_COMPANY_LABEL_STYLE if is_compare else _DCF_COMPANY_LABEL_HIDDEN_STYLE
    kpi_label_style = _KPI_SECTION_LABEL_STYLE if is_compare else {**_KPI_SECTION_LABEL_STYLE, "display": "none"}
    return (ticker_wrap_style, status_wrap_style, kpi_wrap_2_style, kpi_label_style, col2_style,
            valuation_2_style, label_style)


# Builds Compare mode's second Financials column and Valuation panel the
# first time Compare mode turns on, then leaves them in place (hidden by
# render_compare_mode when it's off) so a second ticker's data survives
# toggling back and forth.
@app.callback(
    Output("financials-col-2", "children"),
    Output("valuation-col-2", "children"),
    Input("compare-mode", "data"),
    State("financials-col-2", "children"),
)
def build_compare_panels(is_compare, existing_children):
    if not is_compare or existing_children:
        raise PreventUpdate
    return _financials_valuation_blocks("-2")


# Section spinners (see _section_loading_overlay): shown the moment a new
# stock is picked (ticker-store changes), hidden when that section's own
# data lands. Driven by the lookup itself -- not by Dash's generic loading
# state -- so the price chart's 15-second refresh never flashes them.
#
# Show and hide are separate callbacks on purpose: Dash holds back a
# callback while any of its Inputs is still being produced by an in-flight
# callback, so one callback listening to both ticker-store and, say,
# price-chart.figure (which ticker-store itself triggers) would only ever
# run once the chart had already arrived -- never showing the spinner.
_SECTION_LOADING_IDS = ("price-loading", "kpi-loading", "financials-loading")
app.clientside_callback(
    """
    function(store, rowsStore) {
        if (!store) return Array(3).fill(window.dash_clientside.no_update);
        const show = {display: "flex"}, hide = {display: "none"};
        // A 20s fallback hides them regardless, so an error can't leave
        // one stuck.
        clearTimeout(window.__sectionLoadingTimer);
        window.__sectionLoadingTimer = setTimeout(() => {
            ["price-loading", "kpi-loading", "financials-loading"].forEach(
                (id) => window.dash_clientside.set_props(id, {style: hide}));
        }, 20000);
        // The SEC lookup can finish before this fast ticker resolve does --
        // if the Financials data is already in for this ticker, leave it.
        const financialsLoaded = rowsStore && rowsStore.ticker === store.ticker;
        return [show, show, financialsLoaded ? hide : show];
    }
    """,
    *[Output(_id, "style") for _id in _SECTION_LOADING_IDS],
    Input("ticker-store", "data"),
    State("rows-store", "data"),
    prevent_initial_call=True,
)
for _overlay_id, _done_input in (("price-loading", Input("price-chart", "figure")),
                                 ("kpi-loading", Input("stock-kpi-grid", "children")),
                                 ("financials-loading", Input("results-table", "data"))):
    app.clientside_callback(
        """function(_done) { return {display: "none"}; }""",
        Output(_overlay_id, "style", allow_duplicate=True),
        _done_input,
        prevent_initial_call=True,
    )


def _fast_ticker_store(query):
    """{"ticker", "title"} for `query` from the in-memory ticker map alone
    (no SEC/Yahoo round trip), or None if it doesn't resolve to exactly
    one company -- the SEC lookup alongside it handles the not-found and
    ambiguous (candidate list) cases."""
    if not query or not str(query).strip():
        return None
    try:
        company = resolve_company(query, load_ticker_map(_session))
    except (CompanyLookupError, requests.RequestException):
        return None
    return {"ticker": company["ticker"], "title": company["title"]}


def _fast_lookup_query(triggered, n_submit_query, candidate_clicks, suggestion_clicks, active_cell,
                       holdings_data, holdings_table_id):
    """The query a lookup was just started with, from whichever of the SEC
    lookup callbacks' own triggers fired -- mirrors generate/
    select_company_candidate (and their _2 twins) exactly, so this runs in
    parallel with them on the very same click/Enter."""
    if triggered == holdings_table_id:
        if not active_cell or active_cell.get("column_id") != "symbol" or not holdings_data:
            return None
        return holdings_data[active_cell["row"]]["symbol"] or None
    if isinstance(triggered, dict):
        if not any(candidate_clicks or []) and not any(suggestion_clicks or []):
            return None
        return triggered["ticker"]
    return n_submit_query


# Fast half of a company lookup: resolves the ticker from the in-memory
# ticker map and sets ticker-store immediately, so the price chart, KPI
# tiles and earnings start right away -- in parallel with generate/
# select_company_candidate's SEC lookup (which fills rows-store, the
# financials and the DCF) rather than waiting for it to finish first.
@app.callback(
    Output("ticker-store", "data"),
    Input("company-input", "n_submit"),
    Input({"type": "company-candidate", "ticker": ALL}, "n_clicks"),
    Input({"type": "company-suggestion", "ticker": ALL}, "n_clicks"),
    Input("holdings-table", "active_cell"),
    State("company-input", "value"),
    State("holdings-table", "data"),
)
def resolve_ticker_fast(_n_submit, candidate_clicks, suggestion_clicks, active_cell, query, holdings_data):
    query = _fast_lookup_query(ctx.triggered_id, query, candidate_clicks, suggestion_clicks, active_cell,
                               holdings_data, "holdings-table")
    store = _fast_ticker_store(query)
    if store is None:
        raise PreventUpdate
    return store


@app.callback(
    Output("ticker-store-2", "data"),
    Input("company-input-2", "n_submit"),
    Input({"type": "company-candidate-2", "ticker": ALL}, "n_clicks"),
    Input({"type": "company-suggestion-2", "ticker": ALL}, "n_clicks"),
    Input("holdings-table-2", "active_cell"),
    State("company-input-2", "value"),
    State("holdings-table-2", "data"),
    prevent_initial_call=True,
)
def resolve_ticker_fast_2(_n_submit, candidate_clicks, suggestion_clicks, active_cell, query, holdings_data):
    query = _fast_lookup_query(ctx.triggered_id, query, candidate_clicks, suggestion_clicks, active_cell,
                               holdings_data, "holdings-table-2")
    store = _fast_ticker_store(query)
    if store is None:
        raise PreventUpdate
    return store


@app.callback(
    Output("results-table", "data"),
    Output("status-msg", "children"),
    Output("rows-store", "data"),
    Output("download-btn", "disabled"),
    Output("income-statement-table", "data"),
    Output("income-statement-table", "columns"),
    Output("balance-sheet-table", "data"),
    Output("balance-sheet-table", "columns"),
    Output("cash-flow-table", "data"),
    Output("cash-flow-table", "columns"),
    Output("holdings-table", "data"),
    Output("holdings-table", "columns"),
    Output("view-tabs", "value"),
    Output("growth-tab", "style"),
    Output("income-tab", "style"),
    Output("balance-tab", "style"),
    Output("cashflow-tab", "style"),
    Output("holdings-tab", "style"),
    Output("dcf-wrap", "style"),
    Output("financials-header", "style"),
    Output("view-tabs", "parent_style"),
    Output("no-financials-msg", "style"),
    Output("company-candidates", "children"),
    Output("company-suggestions", "children"),
    Output("dcf-defaults-store", "data"),
    Input("company-input", "n_submit"),
    State("company-input", "value"),
)
def generate(_n_submit, company):
    outputs, candidates = _run_company_lookup(company, _FINANCIALS_YEARS)
    *main_outputs, dcf_defaults = outputs
    return (*main_outputs, _render_company_candidates(candidates, company), None, dcf_defaults)


@app.callback(
    Output("results-table-2", "data"),
    Output("status-msg-2", "children"),
    Output("rows-store-2", "data"),
    Output("download-btn-2", "disabled"),
    Output("income-statement-table-2", "data"),
    Output("income-statement-table-2", "columns"),
    Output("balance-sheet-table-2", "data"),
    Output("balance-sheet-table-2", "columns"),
    Output("cash-flow-table-2", "data"),
    Output("cash-flow-table-2", "columns"),
    Output("holdings-table-2", "data"),
    Output("holdings-table-2", "columns"),
    Output("view-tabs-2", "value"),
    Output("growth-tab-2", "style"),
    Output("income-tab-2", "style"),
    Output("balance-tab-2", "style"),
    Output("cashflow-tab-2", "style"),
    Output("holdings-tab-2", "style"),
    Output("dcf-wrap-2", "style"),
    Output("financials-header-2", "style"),
    Output("view-tabs-2", "parent_style"),
    Output("no-financials-msg-2", "style"),
    Output("company-candidates-2", "children"),
    Output("company-suggestions-2", "children", allow_duplicate=True),
    Output("dcf-defaults-store-2", "data"),
    Input("company-input-2", "n_submit"),
    State("company-input-2", "value"),
    prevent_initial_call=True,
)
def generate_2(_n_submit, company):
    # Compare panel's ticker starts empty (no default), unlike the primary
    # one -- nothing to load until the user actually searches.
    outputs, candidates = _run_company_lookup(company, _FINANCIALS_YEARS)
    *main_outputs, dcf_defaults = outputs
    return (*main_outputs, _render_company_candidates(candidates, company, "company-candidate-2"),
            None, dcf_defaults)


@app.callback(
    Output("results-table", "data", allow_duplicate=True),
    Output("status-msg", "children", allow_duplicate=True),
    Output("rows-store", "data", allow_duplicate=True),
    Output("download-btn", "disabled", allow_duplicate=True),
    Output("income-statement-table", "data", allow_duplicate=True),
    Output("income-statement-table", "columns", allow_duplicate=True),
    Output("balance-sheet-table", "data", allow_duplicate=True),
    Output("balance-sheet-table", "columns", allow_duplicate=True),
    Output("cash-flow-table", "data", allow_duplicate=True),
    Output("cash-flow-table", "columns", allow_duplicate=True),
    Output("holdings-table", "data", allow_duplicate=True),
    Output("holdings-table", "columns", allow_duplicate=True),
    Output("view-tabs", "value", allow_duplicate=True),
    Output("growth-tab", "style", allow_duplicate=True),
    Output("income-tab", "style", allow_duplicate=True),
    Output("balance-tab", "style", allow_duplicate=True),
    Output("cashflow-tab", "style", allow_duplicate=True),
    Output("holdings-tab", "style", allow_duplicate=True),
    Output("dcf-wrap", "style", allow_duplicate=True),
    Output("financials-header", "style", allow_duplicate=True),
    Output("view-tabs", "parent_style", allow_duplicate=True),
    Output("no-financials-msg", "style", allow_duplicate=True),
    Output("company-candidates", "children", allow_duplicate=True),
    Output("company-suggestions", "children", allow_duplicate=True),
    Output("company-input", "value", allow_duplicate=True),
    Output("suppress-next-suggestions", "data", allow_duplicate=True),
    Output("dcf-defaults-store", "data", allow_duplicate=True),
    Output("holdings-table", "active_cell", allow_duplicate=True),
    Output("holdings-table", "selected_cells", allow_duplicate=True),
    Input({"type": "company-candidate", "ticker": ALL}, "n_clicks"),
    Input({"type": "company-suggestion", "ticker": ALL}, "n_clicks"),
    Input("holdings-table", "active_cell"),
    State("holdings-table", "data"),
    prevent_initial_call=True,
)
def select_company_candidate(candidate_clicks, suggestion_clicks, active_cell, holdings_data):
    triggered = ctx.triggered_id
    if triggered == "holdings-table":
        # Only a click on the Symbol cell (not Name/% of Fund) jumps to that
        # holding's ticker.
        if not active_cell or active_cell.get("column_id") != "symbol":
            raise PreventUpdate
        ticker = holdings_data[active_cell["row"]]["symbol"]
        if not ticker:  # a holding from an SEC filing with no matching ticker
            raise PreventUpdate
    else:
        if not any(candidate_clicks) and not any(suggestion_clicks):
            raise PreventUpdate  # fires with all-zero clicks whenever the button list re-renders
        ticker = triggered["ticker"]
    outputs, _candidates = _run_company_lookup(ticker, _FINANCIALS_YEARS)
    *main_outputs, dcf_defaults = outputs
    # Setting company-input's value below re-triggers update_company_suggestions
    # (it watches that same value) — this flag tells that callback to skip
    # showing a dropdown for this one programmatic change, not real typing.
    # active_cell/selected_cells are cleared too, so a stale highlight from
    # this click (or a holdings-table click) doesn't stick around on
    # whatever loads next.
    return (*main_outputs, None, None, ticker, True, dcf_defaults, None, [])


@app.callback(
    Output("results-table-2", "data", allow_duplicate=True),
    Output("status-msg-2", "children", allow_duplicate=True),
    Output("rows-store-2", "data", allow_duplicate=True),
    Output("download-btn-2", "disabled", allow_duplicate=True),
    Output("income-statement-table-2", "data", allow_duplicate=True),
    Output("income-statement-table-2", "columns", allow_duplicate=True),
    Output("balance-sheet-table-2", "data", allow_duplicate=True),
    Output("balance-sheet-table-2", "columns", allow_duplicate=True),
    Output("cash-flow-table-2", "data", allow_duplicate=True),
    Output("cash-flow-table-2", "columns", allow_duplicate=True),
    Output("holdings-table-2", "data", allow_duplicate=True),
    Output("holdings-table-2", "columns", allow_duplicate=True),
    Output("view-tabs-2", "value", allow_duplicate=True),
    Output("growth-tab-2", "style", allow_duplicate=True),
    Output("income-tab-2", "style", allow_duplicate=True),
    Output("balance-tab-2", "style", allow_duplicate=True),
    Output("cashflow-tab-2", "style", allow_duplicate=True),
    Output("holdings-tab-2", "style", allow_duplicate=True),
    Output("dcf-wrap-2", "style", allow_duplicate=True),
    Output("financials-header-2", "style", allow_duplicate=True),
    Output("view-tabs-2", "parent_style", allow_duplicate=True),
    Output("no-financials-msg-2", "style", allow_duplicate=True),
    Output("company-candidates-2", "children", allow_duplicate=True),
    Output("company-suggestions-2", "children", allow_duplicate=True),
    Output("company-input-2", "value", allow_duplicate=True),
    Output("suppress-next-suggestions-2", "data", allow_duplicate=True),
    Output("dcf-defaults-store-2", "data", allow_duplicate=True),
    Output("holdings-table-2", "active_cell", allow_duplicate=True),
    Output("holdings-table-2", "selected_cells", allow_duplicate=True),
    Input({"type": "company-candidate-2", "ticker": ALL}, "n_clicks"),
    Input({"type": "company-suggestion-2", "ticker": ALL}, "n_clicks"),
    Input("holdings-table-2", "active_cell"),
    State("holdings-table-2", "data"),
    prevent_initial_call=True,
)
def select_company_candidate_2(candidate_clicks, suggestion_clicks, active_cell, holdings_data):
    triggered = ctx.triggered_id
    if triggered == "holdings-table-2":
        if not active_cell or active_cell.get("column_id") != "symbol":
            raise PreventUpdate
        ticker = holdings_data[active_cell["row"]]["symbol"]
        if not ticker:  # a holding from an SEC filing with no matching ticker
            raise PreventUpdate
    else:
        if not any(candidate_clicks) and not any(suggestion_clicks):
            raise PreventUpdate
        ticker = triggered["ticker"]
    outputs, _candidates = _run_company_lookup(ticker, _FINANCIALS_YEARS)
    *main_outputs, dcf_defaults = outputs
    return (*main_outputs, None, None, ticker, True, dcf_defaults, None, [])


def _build_suggestions_dropdown(matches, suggestion_type="company-suggestion"):
    _prefetch_fund_names(matches)
    return html.Div(
        [
            html.Button(
                [html.Span(c["ticker"], style={"fontWeight": "700", "marginRight": "8px"}),
                 html.Span(_display_title(c), style={"color": "var(--body-text)"})],
                id={"type": suggestion_type, "ticker": c["ticker"]},
                n_clicks=0,
                style=_SUGGESTION_ROW_STYLE,
            )
            for c in matches
        ],
        style=_SUGGESTIONS_CARD_STYLE,
    )


@app.callback(
    Output("company-suggestions", "children", allow_duplicate=True),
    Output("suppress-next-suggestions", "data"),
    Input("company-input", "value"),
    State("suppress-next-suggestions", "data"),
    prevent_initial_call=True,
)
def update_company_suggestions(query, suppress):
    if suppress:
        return None, False
    if not query or len(query.strip()) < 2:
        return None, False
    try:
        companies = load_ticker_map(_session)
    except requests.RequestException:
        return None, False  # a transient SEC hiccup shouldn't break typing
    matches = search_companies(query, companies, limit=8)
    if not matches:
        return None, False
    return _build_suggestions_dropdown(matches), False


@app.callback(
    Output("company-suggestions-2", "children", allow_duplicate=True),
    Output("suppress-next-suggestions-2", "data"),
    Input("company-input-2", "value"),
    State("suppress-next-suggestions-2", "data"),
    prevent_initial_call=True,
)
def update_company_suggestions_2(query, suppress):
    if suppress:
        return None, False
    if not query or len(query.strip()) < 2:
        return None, False
    try:
        companies = load_ticker_map(_session)
    except requests.RequestException:
        return None, False  # a transient SEC hiccup shouldn't break typing
    matches = search_companies(query, companies, limit=8)
    if not matches:
        return None, False
    return _build_suggestions_dropdown(matches, "company-suggestion-2"), False


def _fmt_ratio(ratio):
    """A call/put ratio to 2 decimals, or 3 below 0.1 -- a stock with
    almost no calls open would otherwise read "0.01 → 0.01" for a 35% move."""
    return f"{ratio:.2f}" if ratio >= 0.1 else f"{ratio:.3f}"


def _build_mover_row(r, rank, kind, mode="price"):
    # Clickable the same way as the Politicians tab's Recent Trades rows
    # (.pol-row hover/tap highlight, underlined name) -- select_mover below
    # reads the ticker straight off the clicked row's id.
    #
    # Same four columns in both modes, so switching keeps the cards' look:
    # "options" rows (load_options_movers) show the call/put ratio moving
    # from the previous snapshot to the latest in place of the price, and
    # the ratio's % change in the pill.
    up = (r.get("change_pct") or 0) >= 0
    color = "var(--up)" if up else "var(--down)"
    mono = {"fontFamily": "'IBM Plex Mono', monospace", "textAlign": "right"}
    if mode == "options":
        prev_ratio, ratio = _fmt_ratio(r["prev_ratio"]), _fmt_ratio(r["ratio"])
        value = html.Span(
            style={**mono, "color": "var(--text)", "whiteSpace": "nowrap"},
            children=[html.Span(prev_ratio, style={"color": "var(--body-text)"}),
                      html.Span(" → ", style={"color": "var(--body-text)"}), ratio],
        )
        change = f"{r['change_pct']:+.1f}%"
        # Shown by custom.js's chart-tooltip, styled like the Plotly charts'
        # hover box -- one line each, like the earnings chart's.
        tooltip = {"data-chart-tip": f"Call/Put: {prev_ratio} → {ratio}\nCalls: {r['call_oi']:,}\n"
                                     f"Puts: {r['put_oi']:,}"}
    else:
        price = r.get("price")
        value = html.Span(f"${price:,.2f}" if price is not None else "—", style={**mono, "color": "var(--text)"})
        change = f"{r['change_pct']:+.2f}%"
        tooltip = {}
    return html.Div(
        id={"type": "mover-row", "kind": kind, "ticker": r["symbol"]},
        n_clicks=0,
        **tooltip,
        className="pol-row",
        style={"display": "grid", "gridTemplateColumns": "22px minmax(0,1fr) auto 78px", "gap": "12px",
               "alignItems": "center", "padding": "11px 0", "borderBottom": "1px solid var(--border)",
               "fontSize": "13px", "cursor": "pointer"},
        children=[
            html.Span(str(rank), style={"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "12px",
                                          "color": "var(--body-text)"}),
            # Ticker with the name beside it on desktop, under it on phones
            # (.mover-id in custom.css).
            html.Div(
                className="mover-id",
                children=[
                    html.Span(r["symbol"], style={**_CLICKABLE_NAME_STYLE,
                                                   "fontFamily": "'IBM Plex Mono', monospace",
                                                   "color": "var(--security-text)"}),
                    html.Span(r["name"], style={"fontSize": "12px", "color": "var(--body-text)",
                                                "whiteSpace": "nowrap", "overflow": "hidden",
                                                "textOverflow": "ellipsis"}),
                ],
            ),
            value,
            html.Span(
                change,
                style={"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "12px", "fontWeight": "600",
                       "textAlign": "center", "padding": "3px 0", "borderRadius": "4px",
                       "backgroundColor": "rgba(76,195,138,0.14)" if up else "rgba(229,103,90,0.14)",
                       "color": color},
            ),
        ],
    )


_MOVERS_EMPTY_MSG_STYLE = {"color": "var(--body-text)", "fontSize": "13px", "margin": "8px 0"}
# Marks a "couldn't load" placeholder: custom.css hides the card holding it
# (.market-unavailable), so a failed Yahoo fetch hides that section rather
# than showing users an error. The text only shows in a browser without
# :has() support.
_UNAVAILABLE_CLASS = "market-unavailable"


@app.callback(
    Output("top-gainers-records", "data"),
    Output("top-losers-records", "data"),
    Output("top-gainers-container", "children"),
    Output("top-losers-container", "children"),
    Output("sp500-heatmap-data", "data"),
    Output("market-overview-container", "children"),
    Output("market-ticker-data", "data"),
    Output("movers-all-records", "data"),
    Output("top-gainers-title", "children"),
    Output("top-losers-title", "children"),
    Output("company-movers-note", "children"),
    Input("company-panel", "children"),
    Input("market-refresh", "n_intervals"),
    State("top-gainers-visible-count", "data"),
    State("top-losers-visible-count", "data"),
    State("movers-mode", "value"),
    prevent_initial_call=True,
)
def load_day_movers(_panel_children, _refresh_ticks, gainers_visible, losers_visible, mode):
    # Also re-runs on market-refresh's ticks so an open tab stays current,
    # but only during market hours: off hours nothing moves. The grace
    # period lets the first tick after the session's cutoff bring in the
    # final numbers. Refreshed movers keep however many rows were scrolled
    # into view.
    if ctx.triggered_id == "market-refresh" and \
            not us_market_session_active(grace_minutes=_MARKET_REFRESH_MS // 60000):
        raise PreventUpdate
    # Fires once the Companies panel itself exists (build_company_panel),
    # same as load_activity_summary does for the Politicians panel. Both
    # screens are fetched in parallel; either failing just leaves that
    # card showing an empty-state message (see _render_mover_rows) rather
    # than taking the other down with it.
    #
    # Returns both cards' first page of rows directly, rather than just
    # the records and leaving render_gainer_rows/render_loser_rows to
    # build them (they only handle scroll-triggered "load more" now).
    # Every callback response costs the Dash renderer ~0.15-0.2s of
    # main-thread work on this (large) panel regardless of payload size,
    # and those two extra round trips landed right as the price chart's
    # own response did -- measured delaying the chart by ~0.6s on open. The
    # S&P 500 heatmap, the overview and the ticker bar ride along in this
    # response for the same reason.
    def fetch(kind):
        try:
            return fetch_day_movers(kind, count=_MOVERS_FETCH_COUNT)
        except PriceDataError:
            return []

    def fetch_index():
        # Both come from the same cached quotes, so this is one fetch.
        try:
            return fetch_sp500_quotes(), fetch_sp500_industry_returns()
        except PriceDataError:
            return ([], {}), []

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        gainers_future = pool.submit(fetch, "gainers")
        losers_future = pool.submit(fetch, "losers")
        index_future = pool.submit(fetch_index)
        gainers, losers = gainers_future.result(), losers_future.result()
        (companies, quotes), industries = index_future.result()
    # The Call/Put Ratio view comes from the committed options snapshot --
    # a local file read, no Yahoo requests -- named from the same S&P 500
    # quotes the heatmap uses.
    all_records = {"price": {"gainers": gainers, "losers": losers}, "options": _options_movers(quotes)}
    mode = mode if mode in _MOVERS_MODES else "price"
    shown_gainers, shown_losers = _movers_lists(all_records, mode)
    return (shown_gainers, shown_losers,
            _render_mover_rows(gainers_visible or _MOVERS_PAGE_SIZE, shown_gainers, "gainers", mode),
            _render_mover_rows(losers_visible or _MOVERS_PAGE_SIZE, shown_losers, "losers", mode),
            _sp500_heatmap_data(industries),
            _build_market_overview(gainers, losers, industries), _market_ticker_views(companies, quotes),
            all_records, *_movers_mode_labels(mode, all_records))


def _options_movers(quotes):
    """load_options_movers' lists, cut to _MOVERS_FETCH_COUNT each and with
    each stock's name added from `quotes` (fetch_sp500_quotes); None until
    the snapshot has two days to compare."""
    movers = load_options_movers()
    if not movers:
        return None

    def named(rows):
        return [{**r, "name": (quotes.get(r["symbol"]) or {}).get("shortName") or r["symbol"]}
                for r in rows[:_MOVERS_FETCH_COUNT]]
    return {"gainers": named(movers["gainers"]), "losers": named(movers["losers"]),
            "as_of": movers["as_of"], "prev_date": movers["prev_date"]}


def _movers_lists(all_records, mode):
    """(gainers, losers) records for `mode` out of movers-all-records."""
    lists = (all_records or {}).get(mode) or {}
    return lists.get("gainers") or [], lists.get("losers") or []


def _short_date(iso):
    d = date.fromisoformat(iso)
    return f"{d:%b} {d.day}"


def _movers_mode_labels(mode, all_records):
    """(gainers title, losers title, note) for the movers cards in `mode`."""
    _label, gainers_title, losers_title = _MOVERS_MODES[mode]
    note = _MOVERS_NOTE
    if mode == "options":
        options = (all_records or {}).get("options")
        note = ("Change in call/put open-interest ratio (next 30 days of expirations) since the previous snapshot, "
                f"among S&P 500 stocks with {OPTIONS_MOVERS_MIN_OI // 1000}K+ contracts open. ")
        note += (f"{_short_date(options['as_of'])} vs. {_short_date(options['prev_date'])}, updated each weekday "
                 "by midday ET") if options else "Updated each weekday by midday ET"
    return gainers_title, losers_title, note


# The ticker bar and heatmap are built in the browser (custom.js) from plain
# data rather than as Dash components: as components they came to ~900, and
# Dash re-checks every component on the page on each update, which froze the
# tab for seconds on a refresh and kept it busy even when idle. These only
# hand the data over; returning no_update leaves the container's prop alone.
app.clientside_callback(
    """function (views) {
        window.renderMarketTicker(document.getElementById("market-ticker-container"), views);
        return window.dash_clientside.no_update;
    }""",
    Output("market-ticker-container", "title"),
    Input("market-ticker-data", "data"),
    prevent_initial_call=True,
)
# The heatmap also opens and closes here (heatmap-toggle): it's only built
# while open, and emptied again on close. Data that hasn't arrived yet (null,
# unlike an empty list from a failed fetch) leaves it to the spinner.
app.clientside_callback(
    """function (sectors, nClicks) {
        const open = (nClicks || 0) % 2 === 1;
        const container = document.getElementById("sp500-heatmap-container");
        if (open && sectors != null) window.renderSp500Heatmap(container, sectors);
        else if (container) container.replaceChildren();
        // An empty list means the quotes fetch failed: hide the whole card,
        // heading included, until a refresh brings data back.
        const card = document.getElementById("heatmap-toggle").closest(".heatmap-card");
        if (card) card.style.display = Array.isArray(sectors) && !sectors.length ? "none" : "";
        return [open ? {marginTop: "4px"} : {display: "none"}, open ? "\u2212" : "+",
                open ? "Hide heatmap" : "Show heatmap"];
    }""",
    Output("heatmap-body-wrap", "style"),
    Output("heatmap-toggle", "children"),
    Output("heatmap-toggle", "title"),
    Input("sp500-heatmap-data", "data"),
    Input("heatmap-toggle", "n_clicks"),
    prevent_initial_call=True,
)


def _ticker_change(pct):
    """(text, direction) for a ticker item's % change."""
    if abs(pct) < 0.005:
        return f"{pct:+.2f}%", "flat"
    return (f"\u25b2 {pct:+.2f}%", "up") if pct > 0 else (f"\u25bc {pct:+.2f}%", "down")


def _market_ticker_views(companies, quotes):
    """The ticker bar's views (Mag 7, commodities, then each sector's largest
    stocks by market cap), from fetch_sp500_quotes, as [{title, items: [{label,
    change, direction}]}] for custom.js's renderMarketTicker. A symbol Yahoo
    didn't quote is left out, and a view left with nothing is dropped."""
    def pct(symbol):
        return (quotes.get(symbol) or {}).get("regularMarketChangePercent")

    views = [("Mag 7", [(s, pct(s)) for s in _TICKER_MAG7]),
             ("Commodities", [(f"{name} ({s})", pct(s)) for name, s in _TICKER_COMMODITIES])]
    for title, yahoo_sector in _TICKER_SECTORS:
        quoted = [c["symbol"] for c in companies
                  if c["sector"] == yahoo_sector and pct(c["symbol"]) is not None and quotes[c["symbol"]].get("marketCap")]
        largest = sorted(quoted, key=lambda s: quotes[s]["marketCap"], reverse=True)[:_TICKER_STOCKS_PER_SECTOR]
        views.append((title, [(s, pct(s)) for s in largest]))
    result = []
    for title, items in views:
        items = [dict(zip(("label", "change", "direction"), (label, *_ticker_change(p))))
                 for label, p in items if p is not None]
        if items:
            result.append({"title": title, "items": items})
    return result


def _overview_name(text):
    return html.Span(text, style=_HEADER_STYLE)


def _overview_pct(pct, text=None):
    """`text` (default: `pct` with its sign) colored by `pct`'s direction,
    left uncolored if it rounds to no move at all."""
    style = {} if abs(pct) < 0.005 else {"color": "var(--up)" if pct > 0 else "var(--down)"}
    return html.Span(text or f"{pct:+.2f}%", style=style)


def _top_movers_phrase(movers, verb):
    def label(mover):
        return [f"{mover['name']} (", _overview_name(mover["symbol"]), ", ",
                _overview_pct(mover["change_pct"]), ")"]
    phrase = [*label(movers[0]), f" {verb} the most"]
    return [*phrase, ", followed by ", *label(movers[1])] if len(movers) > 1 else phrase


def _shown_industries(industries):
    return [row for row in industries
            if row["count"] >= _INDUSTRY_MIN_STOCKS or row["weight_pct"] >= _INDUSTRY_EXEMPT_WEIGHT_PCT]


def _build_market_overview(gainers, losers, industries):
    """The day in a few sentences, from the same rows as the movers cards and
    the heatmap. Worded from the numbers alone, since nothing here knows why a
    stock moved; a source that failed to load just drops its sentences."""
    sentences = []
    shown = _shown_industries(industries)
    if shown:
        # Every industry counts toward the overall average, shown or not, so
        # it keeps tracking the index.
        total_weight = sum(row["weight_pct"] for row in industries)
        average = sum(row["avg_change_pct"] * row["weight_pct"] for row in industries) / total_weight
        move = (["were flat"] if abs(average) < 0.005
                else ["rose " if average > 0 else "fell ", _overview_pct(average, f"{abs(average):.2f}%")])
        higher = sum(row["avg_change_pct"] > 0 for row in shown)
        sentences.append(["S&P 500 stocks ", *move, " on average, with ",
                          f"{higher} of {len(shown)} industries up."])
        strongest = max(shown, key=lambda row: row["avg_change_pct"])
        weakest = min(shown, key=lambda row: row["avg_change_pct"])
        sentences.append([_overview_name(strongest["industry"]), " was the strongest industry (",
                          _overview_pct(strongest["avg_change_pct"]), ") and ",
                          _overview_name(weakest["industry"]), " the weakest (",
                          _overview_pct(weakest["avg_change_pct"]), ")."])
    if gainers:
        sentences.append(["Among US-listed stocks, ", *_top_movers_phrase(gainers, "gained"), "."])
    if losers:
        sentences.append(["On the downside, ", *_top_movers_phrase(losers, "fell"), "."])
    if not sentences:
        return html.P("Couldn't load today's overview right now -- try again shortly.", className=_UNAVAILABLE_CLASS,
                      style=_MOVERS_EMPTY_MSG_STYLE)
    children = [html.Span(_OVERVIEW_LABEL, style={**_HEADER_STYLE, "fontSize": "15px", "display": "block",
                                                    "marginBottom": "4px"})]
    for sentence in sentences:
        children += [*sentence, " "]
    return html.P(children[:-1], style={**_PARA_STYLE, "fontSize": "13px", "margin": "0"})


def _squarify(weights, x, y, width, height):
    """Lay `weights` (largest first) out as treemap rectangles filling the
    given box -- (x, y, width, height) per weight, in the same order. Each
    pass fills one row along the box's shorter side, adding tiles for as long
    as that keeps them closer to square (Bruls et al.'s squarified layout)."""
    scale = width * height / sum(weights)
    areas = [w * scale for w in weights]
    rects, start = [], 0
    while start < len(areas):
        side = min(width, height)

        def worst_ratio(row):
            total = sum(row)
            return max(side * side * max(row) / (total * total), total * total / (side * side * min(row)))

        end = start + 1
        while end < len(areas) and worst_ratio(areas[start:end + 1]) <= worst_ratio(areas[start:end]):
            end += 1
        row = areas[start:end]
        thickness = sum(row) / side
        offset = 0
        for area in row:
            length = area / thickness
            if width >= height:
                rects.append((x, y + offset, thickness, length))
            else:
                rects.append((x + offset, y, length, thickness))
            offset += length
        if width >= height:
            x, width = x + thickness, width - thickness
        else:
            y, height = y + thickness, height - thickness
        start = end
    return rects


def _heatmap_color(pct):
    strength = min(abs(pct) / _HEATMAP_COLOR_LIMIT, 1)
    target = _HEATMAP_UP_RGB if pct >= 0 else _HEATMAP_DOWN_RGB
    channels = (round(n + (t - n) * strength) for n, t in zip(_HEATMAP_NEUTRAL_RGB, target))
    return "rgb({},{},{})".format(*channels)


def _percent_box(rect, parent_width, parent_height):
    x, y, width, height = rect
    return {"left": f"{x / parent_width * 100:.3f}%", "top": f"{y / parent_height * 100:.3f}%",
            "width": f"{width / parent_width * 100:.3f}%", "height": f"{height / parent_height * 100:.3f}%"}


def _heatmap_tile(row, rect, parent_width, parent_height):
    pct_label = f"{row['avg_change_pct']:+.2f}%"
    stocks = f"{row['count']} stock{'' if row['count'] == 1 else 's'}"
    # Which labels show is decided by the tile's rendered size (container
    # queries in custom.css); every tile's details are in its hover tooltip
    # (custom.js shows its aria-label), which also covers the ones too small to label.
    return {"name": row["industry"], "sector": row["sector"], "pct": pct_label,
            "color": _heatmap_color(row["avg_change_pct"]),
            "box": _percent_box(rect, parent_width, parent_height),
            "details": (f"{row['industry']}\n{pct_label} return\n"
                        f"{row['weight_pct']:.2f}% of S&P 500 market cap\n{stocks} · {row['sector']}\n"
                        "Click to list its stocks")}


def _sp500_heatmap_data(industries):
    """Treemap of `industries` (fetch_sp500_industry_returns), grouped into
    labeled sectors, as [{name, box, tiles: [{name, pct, color, box, details}]}]
    for custom.js's renderSp500Heatmap -- empty if there's nothing to show.
    Positioned divs, not a Plotly treemap: the app loads Plotly's basic bundle,
    which has no treemap trace (see _PLOTLY_BASIC_VERSION), and this one chart
    isn't worth the full bundle."""
    industries = _shown_industries(industries)
    if not industries:
        return []
    sectors = {}
    for row in industries:
        sectors.setdefault(row["sector"], []).append(row)
    ordered = sorted(sectors.items(), key=lambda item: -sum(row["weight_pct"] for row in item[1]))
    sector_weights = [sum(row["weight_pct"] for row in rows) for _, rows in ordered]
    sector_rects = _squarify(sector_weights, 0, 0, _HEATMAP_LAYOUT_WIDTH, _HEATMAP_LAYOUT_HEIGHT)
    # Every sector's label strip takes the same height, which costs a short
    # sector a bigger share of its area. Grow each sector by what its label
    # takes so tile areas stay comparable across sectors; a few passes since
    # that reshapes the layout it was measured from.
    for _ in range(4):
        sector_rects = _squarify(
            [weight * rect[3] / (rect[3] - _HEATMAP_SECTOR_LABEL_HEIGHT)
             for weight, rect in zip(sector_weights, sector_rects)],
            0, 0, _HEATMAP_LAYOUT_WIDTH, _HEATMAP_LAYOUT_HEIGHT)
    blocks = []
    for (sector, rows), rect in zip(ordered, sector_rects):
        body_width, body_height = rect[2], rect[3] - _HEATMAP_SECTOR_LABEL_HEIGHT
        tile_rects = _squarify([row["weight_pct"] for row in rows], 0, 0, body_width, body_height)
        blocks.append({"name": sector, "box": _percent_box(rect, _HEATMAP_LAYOUT_WIDTH, _HEATMAP_LAYOUT_HEIGHT),
                       "tiles": [_heatmap_tile(row, tile_rect, body_width, body_height)
                                 for row, tile_rect in zip(rows, tile_rects)]})
    return blocks


def _render_mover_rows(visible_count, records, kind, mode="price"):
    if not records:
        if mode == "options":
            return html.P(_OPTIONS_MOVERS_EMPTY_MSG, style=_MOVERS_EMPTY_MSG_STYLE)
        return html.P("Couldn't load today's movers right now -- try again shortly.", className=_UNAVAILABLE_CLASS,
                      style=_MOVERS_EMPTY_MSG_STYLE)
    return [_build_mover_row(r, i + 1, kind, mode) for i, r in enumerate(records[:visible_count])]


@app.callback(
    Output("top-gainers-container", "children", allow_duplicate=True),
    Input("top-gainers-visible-count", "data"),
    State("top-gainers-records", "data"),
    State("movers-mode", "value"),
    prevent_initial_call=True,
)
def render_gainer_rows(visible_count, records, mode):
    return _render_mover_rows(visible_count, records, "gainers", mode)


@app.callback(
    Output("top-losers-container", "children", allow_duplicate=True),
    Input("top-losers-visible-count", "data"),
    State("top-losers-records", "data"),
    State("movers-mode", "value"),
    prevent_initial_call=True,
)
def render_loser_rows(visible_count, records, mode):
    return _render_mover_rows(visible_count, records, "losers", mode)


@app.callback(
    Output("top-gainers-records", "data", allow_duplicate=True),
    Output("top-losers-records", "data", allow_duplicate=True),
    Output("top-gainers-container", "children", allow_duplicate=True),
    Output("top-losers-container", "children", allow_duplicate=True),
    Output("top-gainers-visible-count", "data", allow_duplicate=True),
    Output("top-losers-visible-count", "data", allow_duplicate=True),
    Output("top-gainers-title", "children", allow_duplicate=True),
    Output("top-losers-title", "children", allow_duplicate=True),
    Output("company-movers-note", "children", allow_duplicate=True),
    Input("movers-mode", "value"),
    State("movers-all-records", "data"),
    State("top-gainers-visible-count", "data"),
    State("top-losers-visible-count", "data"),
    prevent_initial_call=True,
)
def switch_movers_mode(mode, all_records, gainers_visible, losers_visible):
    # Swaps both cards to the other mode's lists from movers-all-records --
    # no fetch -- back at the first page (the clientside callback below
    # scrolls them back to the top to match). Before load_day_movers has
    # filled movers-all-records, only the labels change; it reads the
    # toggle itself when its rows arrive.
    mode = mode if mode in _MOVERS_MODES else "price"
    labels = _movers_mode_labels(mode, all_records)
    if all_records is None:
        return (no_update,) * 6 + labels
    gainers, losers = _movers_lists(all_records, mode)
    # Left alone when already at the first page, so render_*_rows doesn't
    # rebuild the rows this response already carries.
    reset = [no_update if v == _MOVERS_PAGE_SIZE else _MOVERS_PAGE_SIZE for v in (gainers_visible, losers_visible)]
    return (gainers, losers, _render_mover_rows(_MOVERS_PAGE_SIZE, gainers, "gainers", mode),
            _render_mover_rows(_MOVERS_PAGE_SIZE, losers, "losers", mode), *reset, *labels)


app.clientside_callback(
    """
    function(_mode) {
        ["top-gainers-container", "top-losers-container"].forEach(function(id) {
            var container = document.getElementById(id);
            if (container && container.parentElement) container.parentElement.scrollTop = 0;
        });
        return window.dash_clientside.no_update;
    }
    """,
    Output("movers-scroll-reset", "data"),
    Input("movers-mode", "value"),
    prevent_initial_call=True,
)


@app.callback(
    Output("best-returns-container", "children"),
    Input("best-returns-visible-count", "data"),
    State("best-returns-records", "data"),
    prevent_initial_call=True,
)
def render_best_return_rows(visible_count, records):
    return _render_best_return_rows(visible_count, records)


# Infinite scroll for the Managers tab's Best Performing Funds card -- same
# poll as the movers cards below (container's parent is the scroller).
app.clientside_callback(
    """
    function(_n_intervals, visibleCount, records) {
        if (!records || !records.length || visibleCount >= records.length) {
            return window.dash_clientside.no_update;
        }
        var container = document.getElementById("best-returns-container");
        if (!container || container.children.length < visibleCount) {
            return window.dash_clientside.no_update;
        }
        var scroller = container.parentElement;
        // scrollTop > 0: only once the card has actually been scrolled --
        // the first page only just overflows, so "near the bottom" would
        // otherwise already be true before anyone scrolls at all.
        if (scroller.clientHeight === 0 || scroller.scrollTop === 0) return window.dash_clientside.no_update;
        var nearBottom = (scroller.scrollTop + scroller.clientHeight) >= (scroller.scrollHeight - 60);
        if (nearBottom) return Math.min(visibleCount + %(page_size)d, records.length);
        return window.dash_clientside.no_update;
    }
    """ % {"page_size": _BEST_RETURNS_PAGE_SIZE},
    Output("best-returns-visible-count", "data", allow_duplicate=True),
    Input("best-returns-scroll-poll", "n_intervals"),
    State("best-returns-visible-count", "data"),
    State("best-returns-records", "data"),
    prevent_initial_call=True,
)


# Infinite scroll for the movers cards -- identical to the Politicians
# tab's recent-trades-scroll-poll (see there for the poll-not-listener
# and hidden-tab clientHeight guard reasoning).
for _movers_kind in ("top-gainers", "top-losers"):
    app.clientside_callback(
        """
        function(_n_intervals, visibleCount, records) {
            if (!records || !records.length || visibleCount >= records.length) {
                return window.dash_clientside.no_update;
            }
            var container = document.getElementById("%(container)s");
            // Rows not rendered up to visibleCount yet (records just
            // arrived, render_*_rows still in flight) -- the near-empty
            // card would otherwise read as "scrolled to the bottom" and
            // grow the list before anyone's scrolled at all.
            if (!container || container.children.length < visibleCount) {
                return window.dash_clientside.no_update;
            }
            var scroller = container.parentElement;
            if (scroller.clientHeight === 0) return window.dash_clientside.no_update;
            var nearBottom = (scroller.scrollTop + scroller.clientHeight) >= (scroller.scrollHeight - 80);
            if (nearBottom) return Math.min(visibleCount + %(page_size)d, records.length);
            return window.dash_clientside.no_update;
        }
        """ % {"container": f"{_movers_kind}-container", "page_size": _MOVERS_PAGE_SIZE},
        Output(f"{_movers_kind}-visible-count", "data", allow_duplicate=True),
        Input(f"{_movers_kind}-scroll-poll", "n_intervals"),
        State(f"{_movers_kind}-visible-count", "data"),
        State(f"{_movers_kind}-records", "data"),
        prevent_initial_call=True,
    )


# A mover row click loads that ticker the same way typing it and pressing
# Enter would. Safe to write to company-input directly (unlike
# select_global_search_result) since these rows only exist inside the
# already-built Companies panel. suppress-next-suggestions keeps the
# programmatic value change from popping the suggestions dropdown open
# (see update_company_suggestions); scroll-to-lookup-trigger brings the
# chart into view on mobile, where it sits below both movers cards.
@app.callback(
    Output("company-input", "value", allow_duplicate=True),
    Output("company-input", "n_submit", allow_duplicate=True),
    Output("suppress-next-suggestions", "data", allow_duplicate=True),
    Output("scroll-to-lookup-trigger", "data", allow_duplicate=True),
    Input({"type": "mover-row", "kind": ALL, "ticker": ALL}, "n_clicks"),
    State("company-input", "n_submit"),
    State("company-input", "value"),
    prevent_initial_call=True,
)
def select_mover(clicks, current_n_submit, current_value):
    if not any(clicks or []):
        raise PreventUpdate  # fires with all-zero clicks whenever either list re-renders
    ticker = ctx.triggered_id["ticker"]
    # Only suppress when the value actually changes -- re-clicking the
    # already-loaded ticker never fires update_company_suggestions, so a
    # leftover True would swallow the user's next real keystroke instead.
    return ticker, (current_n_submit or 0) + 1, ticker != current_value, "company"


def _industry_stock_row(r, on_watchlist):
    pct = r.get("change_pct")
    up = (pct or 0) >= 0
    return html.Div(
        className="industry-row",
        children=[
            # A mover-row id, so select_mover loads it like a Top Gainers row.
            html.Span(r["symbol"], id={"type": "mover-row", "kind": "industry", "ticker": r["symbol"]},
                      n_clicks=0, className="industry-ticker", title=f"Look up {r['symbol']}"),
            html.Span(r["name"], className="industry-name", title=r["name"]),
            html.Span(_fmt_big_dollars(r.get("market_cap")) or "—", className="num"),
            html.Span(_fmt_count(r["shares_outstanding"]) if r.get("shares_outstanding") else "—",
                      className="num industry-col-shares"),
            html.Span(f"{pct:+.2f}%" if pct is not None else "—",
                      className="industry-pct " + ("industry-pct-up" if up else "industry-pct-down")),
            html.Button("✓" if on_watchlist else "+",
                        id={"type": "industry-watchlist", "ticker": r["symbol"]}, n_clicks=0,
                        className="industry-watch" + (" on" if on_watchlist else ""),
                        title=("Remove from" if on_watchlist else "Add to") + " watchlist"),
        ],
    )


# The table's rows: the S&P 500 (largest first) or the clicked industry's,
# from the heatmap's own cached quotes -- re-read whenever the heatmap data
# refreshes (sp500-heatmap-data), so the two stay in step.
@app.callback(
    Output("industry-stocks-records", "data"),
    Output("industry-stocks-visible-count", "data", allow_duplicate=True),
    Output("industry-stocks-title", "children"),
    Output("industry-stocks-subtitle", "children"),
    Output("industry-stocks-clear", "style"),
    Input("sp500-industry-selected", "data"),
    Input("sp500-heatmap-data", "data"),
    prevent_initial_call=True,
)
def load_industry_stocks(selected, _heatmap):
    industry = (selected or {}).get("industry")
    try:
        records = fetch_sp500_stocks(industry)
    except PriceDataError:
        records = []
    # A new selection starts back at the first page; a data refresh keeps
    # however many rows were scrolled into view.
    count = _INDUSTRY_STOCKS_PAGE_SIZE if ctx.triggered_id == "sp500-industry-selected" else no_update
    if not industry:
        return records, count, _INDUSTRY_STOCKS_ALL_TITLE, _INDUSTRY_STOCKS_HINT, {"display": "none"}
    n = len(records)
    subtitle = f"{selected.get('sector') or ''} · {n} stock{'' if n == 1 else 's'}".lstrip(" ·")
    return records, count, industry, subtitle, {}


@app.callback(
    Output("industry-stocks-container", "children"),
    Input("industry-stocks-visible-count", "data"),
    Input("industry-stocks-records", "data"),
    Input("industry-stocks-sort", "data"),
    Input("watchlist-store", "data"),
    prevent_initial_call=True,
)
def render_industry_stock_rows(visible_count, records, sort, items):
    if not records:
        return html.P("Couldn't load S&P 500 quotes right now -- try again shortly.", style=_MOVERS_EMPTY_MSG_STYLE)
    watched = {str(i["key"]).upper() for i in items or [] if i.get("kind") == "company"}
    ordered = _sort_industry_records(records, sort or _INDUSTRY_STOCKS_DEFAULT_SORT)
    return [_industry_stock_row(r, r["symbol"].upper() in watched)
            for r in ordered[:visible_count or _INDUSTRY_STOCKS_PAGE_SIZE]]


# A header click sorts by that column: largest first for numbers, A-Z for
# text; clicking the sorted column again flips it. Back to the first page.
@app.callback(
    Output("industry-stocks-sort", "data"),
    Output("industry-stocks-visible-count", "data", allow_duplicate=True),
    Input({"type": "industry-sort", "col": ALL}, "n_clicks"),
    State("industry-stocks-sort", "data"),
    prevent_initial_call=True,
)
def change_industry_sort(_clicks, sort):
    if not ctx.triggered or not ctx.triggered[0]["value"]:
        raise PreventUpdate
    col = ctx.triggered_id["col"]
    sort = sort or _INDUSTRY_STOCKS_DEFAULT_SORT
    if sort.get("col") == col:
        return {"col": col, "desc": not sort.get("desc")}, _INDUSTRY_STOCKS_PAGE_SIZE
    return {"col": col, "desc": col not in _INDUSTRY_TEXT_COLUMNS}, _INDUSTRY_STOCKS_PAGE_SIZE


@app.callback(
    Output({"type": "industry-sort", "col": ALL}, "children"),
    Input("industry-stocks-sort", "data"),
    prevent_initial_call=True,
)
def update_industry_sort_labels(sort):
    labels = {col: label for col, label, _ in _INDUSTRY_STOCK_COLUMNS}
    return [_industry_sort_label(o["id"]["col"], labels[o["id"]["col"]], sort or {}) for o in ctx.outputs_list]


# A new sort starts from the top of the table.
app.clientside_callback(
    """
    function(_sort) {
        var rows = document.getElementById("industry-stocks-container");
        if (rows && rows.parentElement) rows.parentElement.scrollTop = 0;
        return window.dash_clientside.no_update;
    }
    """,
    Output("industry-stocks-scroll-poll", "disabled"),
    Input("industry-stocks-sort", "data"),
    prevent_initial_call=True,
)


@app.callback(
    Output("watchlist-store", "data", allow_duplicate=True),
    Input({"type": "industry-watchlist", "ticker": ALL}, "n_clicks"),
    State("industry-stocks-records", "data"),
    State("watchlist-store", "data"),
    prevent_initial_call=True,
)
def toggle_watchlist_industry_stock(_clicks, records, items):
    if not ctx.triggered or not ctx.triggered[0]["value"]:
        raise PreventUpdate  # fires with all-zero clicks whenever the rows re-render
    ticker = ctx.triggered_id["ticker"]
    name = next((r["name"] for r in records or [] if r["symbol"] == ticker), ticker)
    return _commit_watchlist(_toggle_watchlist_item(_watchlist_base(items), "company", ticker, name))


# "Show all": back to the whole index, and the heatmap's tile un-highlighted
# (selectHeatmapIndustry in custom.js also sets sp500-industry-selected).
app.clientside_callback(
    """
    function(n) {
        if (n) window.selectHeatmapIndustry(null);
        return window.dash_clientside.no_update;
    }
    """,
    Output("industry-stocks-clear", "title"),
    Input("industry-stocks-clear", "n_clicks"),
    prevent_initial_call=True,
)

# Infinite scroll -- same poll as the movers cards (the rows container's
# parent is the scroller).
app.clientside_callback(
    """
    function(_n_intervals, visibleCount, records) {
        if (!records || !records.length || visibleCount >= records.length) {
            return window.dash_clientside.no_update;
        }
        var container = document.getElementById("industry-stocks-container");
        if (!container || container.children.length < visibleCount) {
            return window.dash_clientside.no_update;
        }
        var scroller = container.parentElement;
        if (scroller.clientHeight === 0 || scroller.scrollTop === 0) return window.dash_clientside.no_update;
        var nearBottom = (scroller.scrollTop + scroller.clientHeight) >= (scroller.scrollHeight - 80);
        if (nearBottom) return Math.min(visibleCount + %(page_size)d, records.length);
        return window.dash_clientside.no_update;
    }
    """ % {"page_size": _INDUSTRY_STOCKS_PAGE_SIZE},
    Output("industry-stocks-visible-count", "data", allow_duplicate=True),
    Input("industry-stocks-scroll-poll", "n_intervals"),
    State("industry-stocks-visible-count", "data"),
    State("industry-stocks-records", "data"),
    prevent_initial_call=True,
)


_EMPTY_PRICE_HEADER = ("", "", {}, "", "", "", "")


def _price_as_of_text(ticker, range_key):
    """"Nov 13, 11:29 AM UTC-5 · USD": the time of the header's main price
    (the regular session's latest trade) in the exchange's time zone, and
    the quote currency. "" when Yahoo didn't say."""
    meta = fetch_price_as_of(ticker, range_key)
    as_of, currency = meta.get("as_of"), meta.get("currency")
    if as_of is None:
        return currency or ""
    try:
        ts = pd.Timestamp(as_of)
        offset = ts.utcoffset()
    except (TypeError, ValueError):
        return currency or ""
    text = f"{ts:%b} {ts.day}, {ts.hour % 12 or 12}:{ts:%M} {'AM' if ts.hour < 12 else 'PM'}"
    if offset is not None:
        minutes = int(offset.total_seconds() // 60)
        sign = "+" if minutes >= 0 else "-"
        hours, mins = divmod(abs(minutes), 60)
        text += f" UTC{sign}{hours}" + (f":{mins:02d}" if mins else "")
    return f"{text} · {currency}" if currency else text


def _extended_hours_text(df, baseline):
    """The header's "After hours"/"Pre-market" line when the latest 1D bar
    is outside the regular session ("" otherwise): that price and its move
    from the regular close (after hours) or the previous close (pre-market)."""
    if "Extended" not in df.columns or not df["Extended"].iloc[-1]:
        return ""
    regular = df.loc[~df["Extended"], "Close"]
    last = float(df["Close"].iloc[-1])
    if len(regular) and df.index[-1] > regular.index[-1]:
        label, ref = "After hours", float(regular.iloc[-1])
    else:
        label, ref = "Pre-market", baseline or float(df["Close"].iloc[0])
    change = last - ref
    pct = change / ref * 100 if ref else 0.0
    sign, arrow = ("+", "▲") if change >= 0 else ("", "▼")
    return [
        html.Span(label, style={"color": "var(--body-text)", "marginRight": "6px"}),
        html.Span(f"${last:,.2f}", style={"color": "var(--text)", "marginRight": "6px"}),
        html.Span(f"{arrow} {sign}{change:,.2f} ({sign}{pct:.2f}%)",
                  style={"color": "var(--up)" if change >= 0 else "var(--down)"}),
    ]


def _day_baseline(ticker, range_key, df):
    """The previous session's close for the 1D range (None otherwise, or if
    Yahoo doesn't have it -- the header then falls back to the window's
    first point). Every other range measures from the window's start."""
    if range_key != "1D" or df.empty:
        return None
    return fetch_previous_close(ticker, df.index[-1].date())


# Filters price-chart-refresh's 15s ticks down to the ones worth a server
# round trip (and a Yahoo fetch): only while the Companies panel is showing,
# the browser tab is in the foreground, and the range is one that moves
# intraday. Clientside, so a skipped tick costs nothing at all -- the
# interval keeps counting in the browser either way, and the next tick after
# returning to the tab (within 15s) refreshes it.
app.clientside_callback(
    """
    function(n, rangeKey) {
        const panel = document.getElementById("company-panel");
        if (document.visibilityState !== "visible"
                || !panel || panel.style.display === "none"
                || !%(live)s.includes(rangeKey)) {
            return window.dash_clientside.no_update;
        }
        return n;
    }
    """ % {"live": json.dumps(list(LIVE_RANGE_KEYS))},
    Output("price-chart-tick", "data"),
    Input("price-chart-refresh", "n_intervals"),
    State("range-tabs", "value"),
    prevent_initial_call=True,
)


@app.callback(
    Output("price-chart", "figure"),
    Output("stock-header-price", "children"),
    Output("stock-header-change", "children"),
    Output("stock-header-change", "style"),
    Output("stock-header-hi", "children"),
    Output("stock-header-lo", "children"),
    Output("stock-header-ext", "children"),
    Output("stock-header-asof", "children"),
    Input("ticker-store", "data"),
    Input("ticker-store-2", "data"),
    Input("compare-mode", "data"),
    Input("range-tabs", "value"),
    Input("price-chart-tick", "data"),
    Input("theme-store", "data"),
    Input("viewport-is-mobile", "data"),
)
def update_price_chart(store, store2, is_compare, range_key, _n_intervals, theme, mobile):
    if not store:
        return empty_price_figure(theme=theme, mobile=mobile), *_EMPTY_PRICE_HEADER
    ticker = store["ticker"]

    if is_compare and store2:
        ticker2 = store2["ticker"]
        try:
            df1 = fetch_price_history(ticker, range_key)
            df2 = fetch_price_history(ticker2, range_key)
        except PriceDataError as e:
            return empty_price_figure(str(e), theme=theme, mobile=mobile), *_EMPTY_PRICE_HEADER
        except Exception as e:
            return empty_price_figure(f"Price data unavailable: {e}", theme=theme, mobile=mobile), *_EMPTY_PRICE_HEADER
        figure = build_compare_price_figure(df1, ticker, df2, ticker2, range_key, theme=theme, mobile=mobile)
        return (figure, *_price_header_texts(_price_change_stats(df1, _day_baseline(ticker, range_key, df1))), "",
                _price_as_of_text(ticker, range_key))

    try:
        df = fetch_price_history(ticker, range_key, extended=True)
    except PriceDataError as e:
        return empty_price_figure(str(e), theme=theme, mobile=mobile), *_EMPTY_PRICE_HEADER
    except Exception as e:
        return empty_price_figure(f"Price data unavailable: {e}", theme=theme, mobile=mobile), *_EMPTY_PRICE_HEADER
    baseline = _day_baseline(ticker, range_key, df)
    figure = build_price_figure(df, ticker, range_key, theme=theme, mobile=mobile, baseline=baseline)
    ext_text = _extended_hours_text(df, baseline)
    as_of_text = _price_as_of_text(ticker, range_key)
    regular = df[~df["Extended"]] if "Extended" in df.columns else df
    if regular.empty:
        # Before the open: only pre-market bars so far. The big number is
        # the previous close; the pre-market line carries today's move.
        if not baseline:
            return (figure, *_price_header_texts(_price_change_stats(df)), ext_text, as_of_text)
        return (figure, f"${baseline:,.2f}", "Previous close", {"color": "var(--body-text)"},
                "—", "—", ext_text, as_of_text)
    return (figure, *_price_header_texts(_price_change_stats(regular, baseline)), ext_text, as_of_text)


_KPI_TILE_STYLE = {
    "backgroundColor": "var(--card-bg)", "border": "1px solid var(--border)", "borderRadius": "10px",
    "padding": "14px", "display": "flex", "flexDirection": "column", "gap": "6px",
}
_KPI_TILE_LABEL_STYLE = {"fontSize": "11px", "letterSpacing": "0.06em", "textTransform": "uppercase",
                          "color": "var(--body-text)"}
_KPI_TILE_VALUE_STYLE = {"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "19px", "color": "var(--text)"}


_KPI_TILE_SUB_STYLE = {"fontSize": "12px", "color": "var(--body-text)"}


def _kpi_tile(label, value, sub=None, value_id=None, title=None):
    value_span = html.Span(value if value is not None else "—", style=_KPI_TILE_VALUE_STYLE)
    if value_id:
        value_span.id = value_id
    children = [
        html.Span(label, style=_KPI_TILE_LABEL_STYLE),
        value_span,
    ]
    if sub is not None:
        children.append(html.Span(sub, style=_KPI_TILE_SUB_STYLE))
    tile = html.Div(style=_KPI_TILE_STYLE, children=children)
    if title:
        tile.title = title
    return tile


def _fmt_count(n):
    """1250000 -> "1.25M", 1000000 -> "1M", 172506 -> "172.51K", 950 -> "950"."""
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= div:
            return f"{n / div:.2f}".rstrip("0").rstrip(".") + suffix
    return f"{n:,.0f}"


def _put_call_tile(ticker):
    """Put/call open-interest ratio over the next 30 days of expirations,
    with the call and put contract counts underneath (see
    stock_price.fetch_put_call_ratio)."""
    pcr = fetch_put_call_ratio(ticker)
    value = sub = None
    if pcr["ratio"] is not None:
        value = f"{pcr['ratio']:.2f}"
        sub = f"{_fmt_count(pcr['call_oi'])} Calls vs {_fmt_count(pcr['put_oi'])} Puts"
    title = "Put vs. call open interest, options expiring in the next 30 days"
    if pcr.get("as_of"):
        title += f" (as of {_fmt_as_of(pcr['as_of'])})"
    return _kpi_tile("Put/Call Ratio", value, sub, title=title)


def _ownership_tile(overview):
    """Institutional ownership, with insiders and the implied retail share
    (whatever's left) underneath. Institutions' 13F-based figure can top 100% (see
    stock_price._fetch_ticker_overview_uncached), and then there's no
    meaningful remainder to call retail."""
    inst, insiders = overview.get("pct_institutions"), overview.get("pct_insiders")
    value = sub = None
    if inst is not None:
        # "Institutions" rides beside the number in body-sized text, like
        # a unit -- at the value's 19px mono it wouldn't fit the tile.
        value = ["100%+" if inst >= 1 else f"{inst * 100:.1f}%",
                 html.Span("Institutions", style={"marginLeft": "5px", "fontFamily": "'Instrument Sans', system-ui, sans-serif", "fontSize": "13px",
                                                   "color": "var(--body-text)"})]
        parts = []
        if insiders is not None:
            parts.append(f"Insiders {insiders * 100:.1f}%")
            retail = 1 - inst - insiders
            if inst < 1 and retail >= 0:
                parts.append(f"Retail ~{retail * 100:.1f}%")
        sub = " · ".join(parts) or None
    return _kpi_tile("Ownership", value, sub)


def _short_interest_tile(overview):
    """Short interest as a % of float, with days to cover and the change
    in shares short since the prior month's report underneath."""
    pct = overview.get("short_pct_float")
    value = f"{pct * 100:.2f}%" if pct is not None else None
    sub = []
    if overview.get("short_ratio") is not None:
        sub.append(f"{overview['short_ratio']:.1f} days to cover")
    short, prior = overview.get("shares_short"), overview.get("shares_short_prior")
    if short and prior:
        change = short / prior - 1
        if sub:
            sub.append(" · ")
        # More shares short is the bearish direction, so it's the red one.
        sub.append(html.Span(f"{change * 100:+.1f}% vs. prior month",
                             style={"color": "var(--down)" if change > 0 else "var(--up)"}))
    return _kpi_tile("Short Interest", value, sub or None)


def _analyst_tiles(overview):
    """Analyst Rating (% buy, with hold/sell underneath) and Avg Price
    Target (with upside vs. the current price) tiles for the KPI grid."""
    pct_buy, pct_hold, pct_sell = (overview.get(k) for k in ("pct_buy", "pct_hold", "pct_sell"))
    count = overview.get("rating_count")
    rating_value = rating_sub = None
    if pct_buy is not None:
        rating_value = f"{pct_buy * 100:.0f}% Buy"
        rating_sub = [f"{pct_hold * 100:.0f}% Hold · {pct_sell * 100:.0f}% Sell"]
        if count:
            # Hidden on mobile (see .kpi-analyst-count in custom.css).
            rating_sub.append(html.Span(f" · {count} analysts", className="kpi-analyst-count"))

    target = overview.get("target_mean_price")
    price = overview.get("current_price")
    target_value = target_sub = None
    if target is not None:
        target_value = f"${target:,.2f}"
        if price:
            upside = target / price - 1
            target_sub = html.Span(
                f"{upside * 100:+.1f}% vs. price",
                style={"color": "var(--up)" if upside >= 0 else "var(--down)"},
            )
    return [
        _kpi_tile("Analyst Rating", rating_value, rating_sub),
        _kpi_tile("Avg Price Target", target_value, target_sub),
    ]


def _roic_text(store, rows_store):
    """ROIC for the ticker in `store` (ticker-store) from the SEC lookup's
    rows-store -- None until that lookup has finished for this same
    ticker (or if it has no ROIC, e.g. a fund)."""
    if not store or not rows_store or rows_store.get("ticker") != store.get("ticker"):
        return None
    rows = rows_store.get("rows") or []
    roic = rows[-1].get("roic") if rows else None
    return f"{roic * 100:.1f}%" if roic is not None else None


# Two ways to a P/E from SEC data -- price over EPS, and market cap (shares x
# price) over net income -- that disagree by more than this factor mean the
# share count and the price aren't for the same class (BRK-B's price against
# a count that includes BRK-A's), so neither that P/E nor the cap is shown.
_SEC_PE_MAX_DISAGREEMENT = 1.5


def _sec_kpi_values(ticker, rows_store, price):
    """{"market_cap", "pe", "revenue_ttm", "net_margin"} worked out from the
    SEC lookup's figures in rows-store (company_growth_calc.build_kpi_facts)
    and `price`; each None when SEC can't say. All None until that lookup has
    finished for `ticker`."""
    out = dict.fromkeys(("market_cap", "pe", "revenue_ttm", "net_margin"))
    if not rows_store or rows_store.get("ticker") != ticker or not rows_store.get("kpi"):
        return out
    kpi = rows_store["kpi"]
    shares, revenue = kpi.get("shares_outstanding"), kpi.get("revenue_ttm")
    net_income, eps = kpi.get("net_income_ttm"), kpi.get("eps_diluted_ttm")
    market_cap = shares * price if shares and price else None
    pe_from_eps = price / eps if price and eps and eps > 0 else None
    pe_from_income = market_cap / net_income if market_cap and net_income and net_income > 0 else None
    if pe_from_eps and pe_from_income and \
            max(pe_from_eps, pe_from_income) / min(pe_from_eps, pe_from_income) > _SEC_PE_MAX_DISAGREEMENT:
        market_cap = pe_from_eps = pe_from_income = None
    out["market_cap"] = market_cap
    out["pe"] = pe_from_eps or pe_from_income
    out["revenue_ttm"] = revenue if revenue and revenue > 0 else None
    out["net_margin"] = net_income / revenue if out["revenue_ttm"] and net_income is not None else None
    return out


def _kpi_values(ticker, overview, rows_store):
    """The Market Cap, P/E, Revenue and Net Margin tiles' text: Yahoo's
    overview (live or its snapshot, see stock_price.fetch_ticker_overview)
    where it has a figure, else what the SEC lookup gives (_sec_kpi_values),
    else None."""
    figures = {k: overview.get(k) for k in ("market_cap", "revenue_ttm", "net_margin")}
    figures["pe"] = overview.get("trailing_pe")
    if any(v is None for v in figures.values()) and rows_store:
        price = overview.get("current_price") or (fetch_quotes([ticker]).get(ticker.upper()) or {}).get("price")
        for k, v in _sec_kpi_values(ticker, rows_store, price).items():
            if figures[k] is None:
                figures[k] = v
    return {
        "market_cap": _fmt_big_dollars(figures["market_cap"]),
        "pe": f"{figures['pe']:.1f}×" if figures["pe"] is not None else None,
        "revenue": _fmt_big_dollars(figures["revenue_ttm"]),
        "margin": f"{figures['net_margin'] * 100:.1f}%" if figures["net_margin"] is not None else None,
    }


def _company_overview_data(store, rows_store=None, suffix=""):
    """(meta_text, kpi_label, tiles) for a ticker's header meta line, KPI
    section label, and KPI tiles -- shared between update_company_overview
    (which also uses meta_text for the page's own header) and Compare
    mode's update_company_overview_2 (which only needs a label + tiles for
    its second, no-header KPI row). `store` is ticker-store; `rows_store`
    (the SEC lookup's rows-store, passed as State) only supplies ROIC if
    it's already in for this same ticker -- otherwise update_kpi_roic/_2
    fills that one tile in when it arrives."""
    if not store:
        return "", "", []
    ticker = store["ticker"]
    title = store.get("title") or ticker

    # Best-effort: yfinance not having overview data for this ticker (funds,
    # thinly-traded names) shouldn't break the rest of the page -- the KPI
    # tiles just show "—" for whatever's missing.
    try:
        overview = fetch_ticker_overview(ticker)
    except PriceDataError:
        overview = {}

    meta_text = " · ".join(p for p in (overview.get("exchange"), ticker, overview.get("sector")) if p)
    forward_pe = overview.get("forward_pe")
    values = _kpi_values(ticker, overview, rows_store)

    tiles = [
        _kpi_tile("Market Cap", values["market_cap"], value_id=f"kpi-mcap{suffix}"),
        _kpi_tile("P/E (TTM)", values["pe"],
                  f"Forward {forward_pe:.1f}×" if forward_pe is not None else None, value_id=f"kpi-pe{suffix}"),
        _kpi_tile("Revenue TTM", values["revenue"], value_id=f"kpi-revenue{suffix}"),
        _kpi_tile("Net Margin", values["margin"], value_id=f"kpi-margin{suffix}"),
        _kpi_tile("ROIC", _roic_text(store, rows_store), value_id=f"kpi-roic{suffix}"),
        _put_call_tile(ticker),
        *_analyst_tiles(overview),
        _ownership_tile(overview),
        _short_interest_tile(overview),
    ]
    return meta_text, f"{ticker} — {title}", tiles


# Abbreviations that end in "." without ending a sentence ("Apple Inc.
# designs...") -- see _company_description.
_NON_SENTENCE_END = re.compile(r"(?:Inc|Corp|Co|Ltd|Plc|Bros|Jr|Sr|St|Mr|Mrs|Dr|No|vs|approx|[A-Z](?:\.[A-Z])*)\.")
_DESCRIPTION_SHORT_CHARS = 220


def _company_description(summary, industry=None):
    """Yahoo's industry ("Semiconductors"), then its business summary
    (often 1-2K characters) as its first sentence or two, with the rest
    behind a native <details> "Read more" toggle -- no callback needed to
    expand it. Empty when Yahoo has neither (e.g. most funds)."""
    summary = (summary or "").strip()
    industry_line = None
    if industry:
        industry_line = html.Div(
            [html.Span("Industry", style=_KPI_TILE_LABEL_STYLE),
             html.Span(industry, style={"fontSize": "14px", "color": "var(--text)"})],
            style={"display": "flex", "alignItems": "baseline", "gap": "8px", "marginBottom": "6px"})
    if not summary:
        return html.Div(industry_line, style={"marginTop": "16px"}) if industry_line else None
    sentences, current = [], ""
    for chunk in re.split(r"(?<=\.)\s+(?=[A-Z])", summary):
        current = f"{current} {chunk}".strip()
        if not _NON_SENTENCE_END.fullmatch(current.split()[-1]):
            sentences.append(current)
            current = ""
    if current:
        sentences.append(current)
    short, rest = sentences[0], sentences[1:]
    # A second sentence only when the first is brief and the two together
    # still read as a short blurb (Apple's second is a long product list).
    if len(short) < _DESCRIPTION_SHORT_CHARS and rest and len(short) + len(rest[0]) <= 360:
        short, rest = f"{short} {rest[0]}", rest[1:]
    style = {**_PARA_STYLE, "fontSize": "14px", "lineHeight": "1.6", "margin": "0", "maxWidth": "900px"}
    children = [industry_line, html.P(short, style=style)] if industry_line else [html.P(short, style=style)]
    if rest:
        children.append(html.Details(className="company-description-more", children=[
            html.Summary([html.Span("Read more", className="when-closed"),
                          html.Span("Show less", className="when-open")]),
            html.P(" ".join(rest), style={**style, "marginTop": "8px"}),
        ]))
    return html.Div(children, style={"marginTop": "16px"})


# Header meta/name and the KPI tile grid only depend on which ticker is
# loaded, not the selected chart range -- kept as a separate callback from
# update_price_chart above (which does re-run on every range-tabs click)
# so switching ranges doesn't re-hit yfinance for an overview fetch that
# hasn't changed.
@app.callback(
    Output("stock-header-meta", "children"),
    Output("stock-header-name", "children"),
    Output("stock-kpi-label", "children"),
    Output("stock-kpi-grid", "children"),
    Output("dcf-company-label", "children"),
    Output("stock-description", "children"),
    Input("ticker-store", "data"),
    # State, not Input: Dash holds a callback back while any of its Inputs
    # is still being produced by an in-flight callback, so an Input here
    # made the KPI tiles wait for the whole SEC lookup. ROIC catches up
    # via update_kpi_roic instead.
    State("rows-store", "data"),
)
def update_company_overview(store, rows_store):
    meta_text, kpi_label, tiles = _company_overview_data(store, rows_store)
    title = (store or {}).get("title") or (store or {}).get("ticker") or ""
    # Same overview _company_overview_data just fetched -- a cache hit
    # (see fetch_ticker_overview), not a second Yahoo request.
    description = None
    if store:
        try:
            overview = fetch_ticker_overview(store["ticker"])
            description = _company_description(overview.get("business_summary"), overview.get("industry"))
        except PriceDataError:
            pass
    return meta_text, title, kpi_label, tiles, kpi_label, description


# Names the company in no-financials-msg rather than a generic "this
# company" -- in Compare mode the two side-by-side Financials columns
# aren't labeled, so the generic text didn't say which ticker it meant.
# Its own callback (not folded into update_company_overview) so the text
# lands as fast as rows-store does, without waiting on that callback's
# yfinance overview fetch.
def _no_financials_text(store):
    ticker = (store or {}).get("ticker")
    title = (store or {}).get("title")
    if not ticker:
        return "No financials data available for this company."
    return f"No financials data available for {ticker} ({title})." if title else         f"No financials data available for {ticker}."


@app.callback(Output("no-financials-msg", "children"), Input("rows-store", "data"))
def update_no_financials_msg(store):
    return _no_financials_text(store)


@app.callback(Output("no-financials-msg-2", "children"), Input("rows-store-2", "data"))
def update_no_financials_msg_2(store):
    if ctx.triggered_id is None and not store:
        raise PreventUpdate  # layout default already says the same thing
    return _no_financials_text(store)


def _fiscal_quarter_label(report_date, fy_end_month):
    """"Q3 FY26"-style label for the fiscal quarter an earnings report on
    `report_date` covers: the latest fiscal-quarter-end month before the
    report, given the company's fiscal year-end month (12 for calendar)."""
    year, month = report_date.year, report_date.month - 1  # a quarter ends before it's reported
    while (month - fy_end_month) % 3:
        month -= 1
    if month < 1:
        year, month = year - 1, month + 12
    quarter = (month - fy_end_month - 1) % 12 // 3 + 1
    fiscal_year = year if month <= fy_end_month else year + 1
    return f"Q{quarter} FY{fiscal_year % 100:02d}"


def _fy_end_month(fiscal_year_end):
    """Fiscal year-end month from an ISO date (Yahoo's lastFiscalYearEnd, see
    fetch_ticker_overview), falling back to December. A 52/53-week year
    ending in a month's first week (a retailer's "Feb 1") counts as the
    prior month's year-end. Not taken from the SEC rows, so the earnings
    chart doesn't have to wait for the SEC lookup."""
    try:
        end = date.fromisoformat(fiscal_year_end[:10])
    except (TypeError, ValueError):
        return 12
    return (end - timedelta(days=7)).month


_EARNINGS_CHART_HEIGHT = 300


def build_earnings_figure(events, fy_end_month, theme="dark", mobile=False):
    """Estimate (hollow) vs. actual (filled, green beat / red miss) EPS per
    quarter, with the next scheduled report's estimate alone at the right
    edge. Beat/Miss and the $ surprise sit under each quarter's label."""
    colors = _chart_colors(theme)
    if mobile:
        # Last four reported quarters plus the upcoming report (when
        # scheduled), to keep the chart compact on a phone.
        reported = [e for e in events if e["actual"] is not None][-4:]
        events = reported + [e for e in events if e["actual"] is None]
    labels, ticktext = [], []
    est_y, act_y, act_colors, est_hover, act_hover = [], [], [], [], []
    for e in events:
        label = _fiscal_quarter_label(e["date"], fy_end_month)
        labels.append(label)
        est, act = e["estimate"], e["actual"]
        if act is None:
            ticktext.append(f"{label}<br><span style='color:{colors['muted_text']}'>Reports</span>"
                            f"<br>{e['date']:%b} {e['date'].day}")
        elif est is None:
            ticktext.append(label)
        else:
            diff = act - est
            if abs(diff) < 0.005:  # rounds to $0.00 -- neither a beat nor a miss
                ticktext.append(f"{label}<br><span style='color:{colors['muted_text']}'>Met<br>$0.00</span>")
            else:
                color = _PRICE_UP_COLOR if diff > 0 else _PRICE_DOWN_COLOR
                ticktext.append(f"{label}<br><span style='color:{color}'>{'Beat' if diff > 0 else 'Miss'}<br>"
                                f"{'+' if diff > 0 else '−'}${abs(diff):.2f}</span>")
        est_y.append(est)
        act_y.append(act)
        act_colors.append(_PRICE_UP_COLOR if act is None or est is None or act >= est else _PRICE_DOWN_COLOR)
        est_hover.append(f"{label}<br>Estimate: ${est:.2f}" if est is not None else "")
        act_hover.append(f"{label}<br>Actual: ${act:.2f}" if act is not None else "")

    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=labels, y=est_y, name="Estimate", mode="markers",
        marker=dict(size=16, color="rgba(0,0,0,0)", line=dict(color=colors["muted_text"], width=2)),
        hovertext=est_hover, hovertemplate="%{hovertext}<extra></extra>",
    ))
    fig.add_trace(go.Scatter(
        x=labels, y=act_y, name="Actual", mode="markers",
        marker=dict(size=16, color=act_colors),
        hovertext=act_hover, hovertemplate="%{hovertext}<extra></extra>",
    ))
    fig.update_layout(
        height=_EARNINGS_CHART_HEIGHT,
        paper_bgcolor=colors["surface"], plot_bgcolor=colors["surface"],
        margin=dict(l=10, r=10, t=10, b=10),
        showlegend=False,
        hoverlabel=dict(bgcolor=colors["hover_bg"], bordercolor=colors["axis_line"],
                         font=dict(color=colors["primary_text"], size=12)),
        # Same mobile reasoning as build_dcf_figure's dragmode/fixedrange.
        dragmode=False if mobile else "zoom",
        xaxis=dict(showgrid=False, showline=True, linecolor=colors["axis_line"],
                   tickmode="array", tickvals=labels, ticktext=ticktext,
                   tickfont=dict(color=colors["primary_text"], size=11), fixedrange=True),
        yaxis=dict(showgrid=True, gridcolor=colors["gridline"], griddash="dash", zeroline=False,
                   tickprefix="$", tickformat=".2f",
                   tickfont=dict(color=colors["muted_text"], size=11), fixedrange=mobile),
    )
    return fig


def _earnings_summary(events, fy_end_month):
    """Latest reported quarter's estimate vs. actual, above the chart."""
    last = next((e for e in reversed(events) if e["actual"] is not None), None)
    if not last:
        return ""
    parts = [html.B(_fiscal_quarter_label(last["date"], fy_end_month)), "  ○ Estimate "]
    parts.append(f"${last['estimate']:.2f}" if last["estimate"] is not None else "—")
    beat = last["estimate"] is None or last["actual"] >= last["estimate"]
    parts += ["  ", html.Span("●", style={"color": "var(--up)" if beat else "var(--down)"}), " Actual ",
              html.Span(f"${last['actual']:.2f}", style={"color": "var(--up)" if beat else "var(--down)"})]
    return parts


def _earnings_outputs(store, theme, mobile, suffix=""):
    hidden = {"display": "none"}
    if not store:
        return None, "", hidden
    try:
        events = fetch_earnings_history(store["ticker"])
    except PriceDataError:
        return None, "", hidden
    try:
        fy_end = _fy_end_month(fetch_ticker_overview(store["ticker"]).get("fiscal_year_end"))
    except PriceDataError:
        fy_end = 12
    graph = dcc.Graph(id=f"earnings-chart{suffix}", config={"displayModeBar": False},
                      figure=build_earnings_figure(events, fy_end, theme=theme, mobile=mobile))
    return graph, _earnings_summary(events, fy_end), {"marginBottom": "44px"}


@app.callback(
    Output("earnings-chart-holder", "children"),
    Output("earnings-summary", "children"),
    Output("earnings-wrap", "style"),
    Input("ticker-store", "data"),
    Input("theme-store", "data"),
    Input("viewport-is-mobile", "data"),
)
def update_earnings_chart(store, theme, mobile):
    return _earnings_outputs(store, theme, mobile)


@app.callback(
    Output("earnings-chart-holder-2", "children"),
    Output("earnings-summary-2", "children"),
    Output("earnings-wrap-2", "style"),
    Input("ticker-store-2", "data"),
    Input("theme-store", "data"),
    Input("viewport-is-mobile", "data"),
)
def update_earnings_chart_2(store, theme, mobile):
    # Nothing to show (or re-theme) until Compare mode has a second ticker.
    if not store and ctx.triggered_id != "ticker-store-2":
        raise PreventUpdate
    return _earnings_outputs(store, theme, mobile, suffix="-2")


# --- Options section (below Earnings) ----------------------------------------
# Two charts from stock_price.fetch_option_chain: open interest by strike for
# one expiration (picked in options-expiry), and at-the-money implied
# volatility across expirations, labeled with the move it prices in.

_OPTIONS_CHART_HEIGHT = 400
_OPTIONS_CALL_COLOR = _PRICE_UP_COLOR
_OPTIONS_PUT_COLOR = _PRICE_DOWN_COLOR
_OPTIONS_IV_COLOR = _DCF_FCF_BAR_COLOR
# Strikes shown in the open-interest chart: those within this share of the
# price, then at most this many nearest it, so a $5-increment chain on an
# $800 stock doesn't become 60 hairline bars.
_OPTIONS_STRIKE_RANGE = 0.2
_OPTIONS_MAX_STRIKES = 40
_OPTIONS_MAX_STRIKES_MOBILE = 24


def _fmt_strike(k):
    return f"${k:,.0f}" if k == int(k) else f"${k:,.2f}".rstrip("0")


def _expiry_label(e):
    """"Jan 15, 2027 · 27 days"."""
    d = date.fromisoformat(e["date"])
    days = "today" if e["days"] <= 0 else f"{e['days']} day{'s' if e['days'] != 1 else ''}"
    return f"{d:%b} {d.day}, {d.year} · {days}"


def _expiry_option_label(e):
    """The dropdown's shorter "Jan 15 '27 · 27d · Monthly"."""
    d = date.fromisoformat(e["date"])
    days = "today" if e["days"] <= 0 else f"{e['days']}d"
    return f"{d:%b} {d.day} '{d:%y} · {days}" + (" · Monthly" if e["monthly"] else "")


def _default_expiry(chain):
    """The nearest monthly expiration at least a week out -- where most
    open interest sits -- else the nearest one of any kind."""
    exps = chain["expirations"]
    return next((e["date"] for e in exps if e["monthly"] and e["days"] >= 7), exps[0]["date"])


def _strike_window(e, spot, mobile):
    """Indexes into e["strikes"] to chart: within _OPTIONS_STRIKE_RANGE of
    `spot`, cut to the _OPTIONS_MAX_STRIKES(_MOBILE) nearest it."""
    strikes = e["strikes"]
    limit = _OPTIONS_MAX_STRIKES_MOBILE if mobile else _OPTIONS_MAX_STRIKES
    near = [i for i, k in enumerate(strikes) if abs(k / spot - 1) <= _OPTIONS_STRIKE_RANGE]
    if len(near) < 5:  # a thin chain with wide strikes: just take the nearest
        near = range(len(strikes))
    return sorted(sorted(near, key=lambda i: abs(strikes[i] - spot))[:limit])


def _nice_step(m):
    """A round tick step (1/2/2.5/5 x 10^n) splitting 0..m in about two."""
    if m <= 0:
        return 1
    raw = m / 2
    mag = 10 ** math.floor(math.log10(raw))
    return next(s * mag for s in (1, 2, 2.5, 5, 10) if s * mag >= raw)


def build_oi_by_strike_figure(e, spot, theme="dark", mobile=False):
    """Mirrored horizontal bars for one expiration: put open interest to the
    left, call open interest to the right, strikes up the side, with the
    current price and max-pain strike drawn across."""
    colors = _chart_colors(theme)
    idx = _strike_window(e, spot, mobile)
    strikes = [e["strikes"][i] for i in idx]
    calls = [e["call_oi"][i] for i in idx]
    puts = [e["put_oi"][i] for i in idx]
    call_vol = [e["call_volume"][i] for i in idx]
    put_vol = [e["put_volume"][i] for i in idx]
    hover = [f"Strike {_fmt_strike(k)}" for k in strikes]

    fig = go.Figure()
    fig.add_trace(go.Bar(
        y=strikes, x=[-p for p in puts], orientation="h", name="Puts", marker_color=_OPTIONS_PUT_COLOR,
        customdata=list(zip(puts, put_vol)), hovertext=hover,
        hovertemplate="%{hovertext}<br>Puts: %{customdata[0]:,} open · %{customdata[1]:,} traded<extra></extra>",
    ))
    fig.add_trace(go.Bar(
        y=strikes, x=calls, orientation="h", name="Calls", marker_color=_OPTIONS_CALL_COLOR,
        customdata=list(zip(calls, call_vol)), hovertext=hover,
        hovertemplate="%{hovertext}<br>Calls: %{customdata[0]:,} open · %{customdata[1]:,} traded<extra></extra>",
    ))

    # Symmetric x axis, labeled with plain (unsigned) contract counts.
    peak = max(calls + puts + [1])
    step = _nice_step(peak)
    ticks = [i * step for i in range(-math.ceil(peak / step), math.ceil(peak / step) + 1)]
    span = max(abs(t) for t in ticks)

    gap = min((b - a for a, b in zip(strikes, strikes[1:])), default=1)
    lines = [(spot, f"Price {_fmt_strike(round(spot, 2))}", "dash", colors["primary_text"])]
    if e["max_pain"] is not None and strikes[0] <= e["max_pain"] <= strikes[-1]:
        lines.append((e["max_pain"], f"Max pain {_fmt_strike(e['max_pain'])}", "dot", colors["muted_text"]))
    shapes, annotations = [], []
    for y, text, dash, color in lines:
        shapes.append(dict(type="line", xref="paper", x0=0, x1=1, y0=y, y1=y,
                           line=dict(color=color, width=1, dash=dash)))
        # Price label on the right, max pain on the left, so they don't
        # collide when the two strikes are close.
        right = text.startswith("Price")
        annotations.append(dict(xref="paper", x=1 if right else 0, xanchor="right" if right else "left",
                                y=y, yanchor="bottom", text=text, showarrow=False,
                                font=dict(color=color, size=11), bgcolor=colors["surface"]))
    for x, text, anchor in ((0, "◀ Puts", "left"), (1, "Calls ▶", "right")):
        annotations.append(dict(xref="paper", yref="paper", x=x, y=1.0, xanchor=anchor, yanchor="bottom",
                                text=text, showarrow=False,
                                font=dict(color=_OPTIONS_PUT_COLOR if x == 0 else _OPTIONS_CALL_COLOR, size=12)))

    fig.update_layout(
        height=_OPTIONS_CHART_HEIGHT + (40 if mobile else 0),
        barmode="relative", bargap=0.15,
        paper_bgcolor=colors["surface"], plot_bgcolor=colors["surface"],
        margin=dict(l=10, r=10, t=24, b=10),
        showlegend=False, shapes=shapes, annotations=annotations,
        hoverlabel=dict(bgcolor=colors["hover_bg"], bordercolor=colors["axis_line"],
                        font=dict(color=colors["primary_text"], size=12)),
        hovermode="y unified" if not mobile else "closest",
        dragmode=False,
        xaxis=dict(range=[-span * 1.05, span * 1.05], tickvals=ticks, ticktext=[_fmt_count(abs(t)) for t in ticks],
                   showgrid=True, gridcolor=colors["gridline"], griddash="dash",
                   zeroline=True, zerolinecolor=colors["axis_line"],
                   tickfont=dict(color=colors["muted_text"], size=11), fixedrange=True),
        yaxis=dict(range=[strikes[0] - gap * 0.6, strikes[-1] + gap * 0.6], showgrid=False,
                   tickprefix="$", tickformat=",~f", tickfont=dict(color=colors["muted_text"], size=11),
                   fixedrange=True),
    )
    return fig


def _oi_summary(e):
    """Max pain, put/call ratio and the biggest call and put strikes of the
    expiration, above its chart."""
    parts = []
    if e["max_pain"] is not None:
        parts.append(["Max pain ", html.B(_fmt_strike(e["max_pain"]))])
    call_total, put_total = sum(e["call_oi"]), sum(e["put_oi"])
    if call_total:
        parts.append(["Put/Call ", html.B(f"{put_total / call_total:.2f}")])
    for label, oi, color in (("Top call", e["call_oi"], "var(--up)"), ("Top put", e["put_oi"], "var(--down)")):
        if any(oi):
            i = max(range(len(oi)), key=oi.__getitem__)
            parts.append([f"{label} ", html.B(_fmt_strike(e["strikes"][i]), style={"color": color}),
                          f" ({_fmt_count(oi[i])})"])
    out = []
    for p in parts:
        if out:
            out.append("  ·  ")
        out.extend(p)
    return out


def build_iv_term_figure(chain, earnings_date=None, theme="dark", mobile=False):
    """At-the-money implied volatility per expiration, each point labeled
    with the ±% move it prices in by then, and the next earnings report
    marked when it falls in range -- the usual reason for a bump."""
    colors = _chart_colors(theme)
    spot = chain["spot"]
    points = [e for e in chain["expirations"] if e["atm_iv"] is not None and e["expected_move"] is not None]
    x = [e["date"] for e in points]
    y = [e["atm_iv"] * 100 for e in points]
    move_pct = [e["expected_move"] / spot * 100 for e in points]
    # Only the monthlies get a ±% label: the near weeklies sit days apart
    # at the left edge, where their labels would pile up. Hover has them all.
    text = [f"±{m:.1f}%" if e["monthly"] else "" for e, m in zip(points, move_pct)]
    hover = [f"{_expiry_label(e)}<br>IV {e['atm_iv'] * 100:.1f}%<br>"
             f"Expected move ±${e['expected_move']:,.2f} (±{m:.1f}%)<br>"
             f"Range ${spot - e['expected_move']:,.2f} – ${spot + e['expected_move']:,.2f}"
             for e, m in zip(points, move_pct)]

    fig = go.Figure(go.Scatter(
        x=x, y=y, mode="lines+markers+text", text=text, textposition="top center",
        textfont=dict(color=colors["primary_text"], size=10),
        line=dict(color=_OPTIONS_IV_COLOR, width=2),
        marker=dict(size=[9 if e["monthly"] else 6 for e in points], color=_OPTIONS_IV_COLOR),
        hovertext=hover, hovertemplate="%{hovertext}<extra></extra>",
    ))
    shapes, annotations = [], []
    if earnings_date and x and x[0] <= earnings_date.isoformat() <= x[-1]:
        shapes.append(dict(type="line", yref="paper", y0=0, y1=1, x0=earnings_date.isoformat(),
                           x1=earnings_date.isoformat(), line=dict(color=colors["muted_text"], width=1, dash="dot")))
        annotations.append(dict(yref="paper", y=1, yanchor="bottom", x=earnings_date.isoformat(),
                                text=f"Earnings {earnings_date:%b} {earnings_date.day}", showarrow=False,
                                font=dict(color=colors["muted_text"], size=11)))
    lo, hi = (min(y), max(y)) if y else (0, 1)
    pad = max((hi - lo) * 0.25, 2)
    fig.update_layout(
        height=_OPTIONS_CHART_HEIGHT,
        paper_bgcolor=colors["surface"], plot_bgcolor=colors["surface"],
        margin=dict(l=10, r=10, t=24, b=10),
        showlegend=False, shapes=shapes, annotations=annotations,
        hoverlabel=dict(bgcolor=colors["hover_bg"], bordercolor=colors["axis_line"],
                        font=dict(color=colors["primary_text"], size=12)),
        dragmode=False,
        xaxis=dict(type="date", showgrid=False, showline=True, linecolor=colors["axis_line"],
                   tickformat="%b '%y", tickfont=dict(color=colors["muted_text"], size=11), fixedrange=True),
        yaxis=dict(range=[max(lo - pad, 0), hi + pad], showgrid=True, gridcolor=colors["gridline"],
                   griddash="dash", zeroline=False, ticksuffix="%",
                   tickfont=dict(color=colors["muted_text"], size=11), fixedrange=True),
    )
    return fig


def _iv_summary(chain, expiry):
    """The move priced in by the picked expiration, above the IV chart."""
    e = next((e for e in chain["expirations"] if e["date"] == expiry), None)
    if not e or e["expected_move"] is None:
        return ""
    spot, move = chain["spot"], e["expected_move"]
    d = date.fromisoformat(e["date"])
    return [f"By {d:%b} {d.day}: ±", html.B(f"${move:,.2f}"), f" (±{move / spot * 100:.1f}%), ",
            f"${spot - move:,.2f} – ${spot + move:,.2f}", "  ·  IV ", html.B(f"{e['atm_iv'] * 100:.1f}%")]


def _next_earnings_date(ticker):
    try:
        events = fetch_earnings_history(ticker)
    except PriceDataError:
        return None
    return next((e["date"] for e in events if e["actual"] is None), None)


# Put/call open-interest ratios read as a lean either way past these; in
# between, the two sides are "roughly balanced".
_PC_BULLISH_BELOW = 0.7
_PC_BEARISH_ABOVE = 1.3
# At-the-money IV -> the plain word for it (annualized; the S&P 500 itself
# usually sits around 15-20%).
_IV_WORDS = ((0.2, "low"), (0.35, "moderate"), (0.6, "high"), (float("inf"), "very high"))
# IV this much higher in the first expiration after earnings than the last
# one before it counts as the market bracing for the report.
_EARNINGS_IV_BUMP = 0.02


def _pct_from(k, spot):
    pct = (k / spot - 1) * 100
    return f"{abs(pct):.0f}% {'above' if pct >= 0 else 'below'} today's price"


def _options_takeaways(ticker, chain, e, earnings_date):
    """Two plain-English lines above the charts: what the open interest for
    the picked expiration leans toward, and the price range its implied
    volatility points to (with a word on earnings when IV bumps for it)."""
    spot = chain["spot"]
    d = date.fromisoformat(e["date"])
    when = f"{d:%b} {d.day}"
    lines = []

    call_total, put_total = sum(e["call_oi"]), sum(e["put_oi"])
    if call_total and put_total:
        ratio = put_total / call_total
        if ratio < _PC_BULLISH_BELOW:
            lean = [html.B("Leaning bullish: "),
                    f"for {when}, traders hold {1 / ratio:.1f} calls (bets the price rises) for every put "
                    "(bets it falls)."]
        elif ratio > _PC_BEARISH_ABOVE:
            lean = [html.B("Leaning cautious: "),
                    f"for {when}, traders hold {ratio:.1f} puts (bets the price falls, or insurance "
                    "against it) for every call (bets it rises)."]
        else:
            lean = [html.B("Balanced: "),
                    f"for {when}, bets the price rises (calls) and bets it falls (puts) are roughly even."]
        top_call = e["strikes"][max(range(len(e["call_oi"])), key=e["call_oi"].__getitem__)]
        top_put = e["strikes"][max(range(len(e["put_oi"])), key=e["put_oi"].__getitem__)]
        lean.append(f" The most popular call is at {_fmt_strike(top_call)} ({_pct_from(top_call, spot)}), "
                    f"the most popular put at {_fmt_strike(top_put)} ({_pct_from(top_put, spot)}).")
        lines.append(lean)

    if e["expected_move"] is not None:
        move, iv = e["expected_move"], e["atm_iv"]
        word = next(w for limit, w in _IV_WORDS if iv < limit)
        vol = [html.B("Expected range: "),
               f"option prices imply about a 2-in-3 chance {ticker} ends between ",
               html.B(f"${spot - move:,.2f} and ${spot + move:,.2f}"),
               f" on {when} (±{move / spot * 100:.1f}%), a {word} level of expected volatility."]
        if earnings_date:
            pts = [x for x in chain["expirations"] if x["atm_iv"] is not None and x["days"] > 0]
            before = [x for x in pts if date.fromisoformat(x["date"]) < earnings_date]
            after = [x for x in pts if date.fromisoformat(x["date"]) >= earnings_date]
            if before and after and after[0]["atm_iv"] - before[-1]["atm_iv"] >= _EARNINGS_IV_BUMP:
                vol.append(f" Volatility steps up after the {earnings_date:%b} {earnings_date.day} earnings "
                           "report, so traders expect a bigger move around it.")
        lines.append(vol)

    return [html.Div(line, style={"marginBottom": "4px"}) for line in lines]


def _options_note(chain):
    as_of = ""
    if chain.get("as_of"):
        t = datetime.fromisoformat(chain["as_of"])
        as_of = f" Price as of {t:%b} {t.day}, {t.hour % 12 or 12}:{t:%M %p} ET."
    return ("Quotes are 15-minute delayed. Open interest is from the last session's settlement; "
            "expected move is one standard deviation, price × IV × √(days/365)." + as_of)


def _options_outputs(store, theme, mobile, current_expiry):
    """update_options' outputs: wrap style, note, IV chart holder, expiration
    options and value, and options-store."""
    hidden = {"display": "none"}
    empty = (hidden, "", None, [], None, None)
    if not store:
        return empty
    ticker = store["ticker"]
    try:
        chain = fetch_option_chain(ticker)
    except PriceDataError:
        return empty
    options = [{"label": _expiry_option_label(e), "value": e["date"]} for e in chain["expirations"]]
    # A theme or layout change re-runs this too; keep the picked expiration.
    expiry = current_expiry if current_expiry in {o["value"] for o in options} \
        and ctx.triggered_id in ("theme-store", "viewport-is-mobile") else _default_expiry(chain)
    iv_graph = dcc.Graph(config={"displayModeBar": False},
                         figure=build_iv_term_figure(chain, _next_earnings_date(ticker), theme=theme, mobile=mobile))
    return ({"marginBottom": "24px"}, _options_note(chain), iv_graph, options, expiry,
            {"ticker": ticker, "theme": theme, "mobile": mobile})


def _options_oi_outputs(options_store, expiry):
    """update_options_oi's outputs: the open-interest chart, the summaries
    above each chart, and the plain-English takeaways above both -- all
    for the picked expiration."""
    empty = (None, "", "", "")
    if not options_store or not expiry:
        return empty
    ticker = options_store["ticker"]
    try:
        chain = fetch_option_chain(ticker)
    except PriceDataError:
        return empty
    e = next((e for e in chain["expirations"] if e["date"] == expiry), None)
    if not e:
        return empty
    graph = dcc.Graph(config={"displayModeBar": False},
                      figure=build_oi_by_strike_figure(e, chain["spot"], theme=options_store["theme"],
                                                       mobile=options_store["mobile"]))
    return (graph, _oi_summary(e), _iv_summary(chain, expiry),
            _options_takeaways(ticker, chain, e, _next_earnings_date(ticker)))


@app.callback(
    Output("options-wrap", "style"),
    Output("options-note", "children"),
    Output("options-iv-holder", "children"),
    Output("options-expiry", "options"),
    Output("options-expiry", "value"),
    Output("options-store", "data"),
    Input("ticker-store", "data"),
    Input("theme-store", "data"),
    Input("viewport-is-mobile", "data"),
    State("options-expiry", "value"),
)
def update_options(store, theme, mobile, current_expiry):
    return _options_outputs(store, theme, mobile, current_expiry)


@app.callback(
    Output("options-wrap-2", "style"),
    Output("options-note-2", "children"),
    Output("options-iv-holder-2", "children"),
    Output("options-expiry-2", "options"),
    Output("options-expiry-2", "value"),
    Output("options-store-2", "data"),
    Input("ticker-store-2", "data"),
    Input("theme-store", "data"),
    Input("viewport-is-mobile", "data"),
    State("options-expiry-2", "value"),
)
def update_options_2(store, theme, mobile, current_expiry):
    if not store and ctx.triggered_id != "ticker-store-2":
        raise PreventUpdate
    return _options_outputs(store, theme, mobile, current_expiry)


@app.callback(
    Output("options-oi-holder", "children"),
    Output("options-oi-summary", "children"),
    Output("options-iv-summary", "children"),
    Output("options-takeaways", "children"),
    Input("options-store", "data"),
    Input("options-expiry", "value"),
)
def update_options_oi(options_store, expiry):
    return _options_oi_outputs(options_store, expiry)


@app.callback(
    Output("options-oi-holder-2", "children"),
    Output("options-oi-summary-2", "children"),
    Output("options-iv-summary-2", "children"),
    Output("options-takeaways-2", "children"),
    Input("options-store-2", "data"),
    Input("options-expiry-2", "value"),
)
def update_options_oi_2(options_store, expiry):
    return _options_oi_outputs(options_store, expiry)


# --- News card (above Earnings) ---------------------------------------------
# Built from social_brief's digest: top headlines, then a row of three tiles
# (StockTwits sentiment, Polymarket odds, the busiest discussion thread).
# All of it is internet text, so
# it's only ever put into plain components (never Markdown), and
# social_brief has already dropped any link that isn't http(s).

_NEWS_HEADLINES = 5
_NEWS_MUTED_STYLE = {"fontSize": "12px", "color": "var(--body-text)"}
_NEWS_LIST_STYLE = {"listStyle": "none", "padding": "0", "margin": "0",
                    "display": "flex", "flexDirection": "column", "gap": "10px"}


def _news_link(text, href, style=None):
    return html.A(text, href=href, target="_blank", rel="noopener noreferrer",
                  className="news-link", style=style)


def _news_date(iso):
    """'2026-12-11' -> 'Dec 11'."""
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return ""
    return f"{d:%b} {d.day}"


def _news_ago(fetched_at):
    mins = max(0, int((time.time() - (fetched_at or 0)) // 60))
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    hours = mins // 60
    return f"{hours} hour{'s' if hours > 1 else ''} ago"


def _news_meta(*parts):
    return html.Div(" · ".join(p for p in parts if p), style=_NEWS_MUTED_STYLE)


def _news_article_rows(articles):
    return html.Ul(style=_NEWS_LIST_STYLE, children=[
        html.Li([_news_link(a["title"], a["url"], {"fontWeight": "600", "fontSize": "14px"}),
                 _news_meta(a["publisher"], _news_date(a["date"]))])
        for a in articles])


def _news_tile(label, children):
    return html.Div(style={**_KPI_TILE_STYLE, "gap": "8px"},
                    children=[html.Span(label, style=_KPI_TILE_LABEL_STYLE), *children])


def _news_sentiment_tile(s):
    tagged = s["bullish"] + s["bearish"]
    if not tagged:
        return None
    pct = round(100 * s["bullish"] / tagged)
    bullish = pct >= 50
    return _news_tile("StockTwits sentiment", [
        html.Span(f"{pct}% bullish" if bullish else f"{100 - pct}% bearish",
                  style={**_KPI_TILE_VALUE_STYLE, "color": "var(--up)" if bullish else "var(--down)"}),
        html.Div(className="news-sentiment-bar", children=[
            html.Div(style={"width": f"{pct}%", "backgroundColor": "var(--up)"}),
            html.Div(style={"width": f"{100 - pct}%", "backgroundColor": "var(--down)"}),
        ]),
        html.Span(f"{s['bullish']} bullish · {s['bearish']} bearish of the last {s['sample']} posts",
                  style=_KPI_TILE_SUB_STYLE),
    ])


def _news_market_line(m):
    return html.Div(style={"display": "flex", "gap": "10px", "alignItems": "baseline",
                           "justifyContent": "space-between"},
                    children=[_news_link(m["question"], m["url"], {"fontSize": "13px"}),
                              html.B(f"{m['odds'] * 100:.0f}%",
                                     style={"fontFamily": "'IBM Plex Mono', monospace",
                                            "color": "var(--text)", "whiteSpace": "nowrap"})])


def _news_markets_tile(markets):
    return _news_tile("Polymarket odds", [_news_market_line(m) for m in markets[:2]])


def _news_discussion_meta(t):
    return _news_meta(t["source"], _news_date(t["date"]),
                      f"{t['points']:,} points" if t["points"] else "",
                      f"{t['comments']:,} comments" if t["comments"] else "")


def _news_discussion_tile(threads):
    top = max(threads, key=lambda t: (t["comments"] + t["points"], t["date"]))
    return _news_tile("Most-discussed thread", [
        _news_link(top["title"], top["thread_url"], {"fontSize": "13px", "fontWeight": "600"}),
        _news_discussion_meta(top),
    ])


def _news_card(d):
    tiles = [t for t in (
        _news_sentiment_tile(d["sentiment"]) if d.get("sentiment") else None,
        _news_markets_tile(d["markets"]) if d.get("markets") else None,
        _news_discussion_tile(d["discussions"]) if d.get("discussions") else None,
    ) if t is not None]
    children = [_news_meta("Last 30 days", f"updated {_news_ago(d.get('fetched_at'))}")]
    if d.get("news"):
        children.append(html.Div(style={"marginTop": "12px"},
                                 children=_news_article_rows(d["news"][:_NEWS_HEADLINES])))
    if tiles:
        children.append(html.Div(className="news-tiles", children=tiles))
    return children


def _news_loading():
    return html.Div(style={**_NEWS_MUTED_STYLE, "display": "flex", "alignItems": "center", "gap": "8px"},
                    children=[html.Div(className="spinner news-spinner"),
                              "Searching news, prediction markets and social posts…"])


def _news_outputs(store, n_intervals):
    """(wrap style, body, poll disabled, poll n_intervals) for one ticker."""
    hidden = {"display": "none"}
    shown = {"marginBottom": "24px"}
    from_poll = ctx.triggered_id is not None and str(ctx.triggered_id).startswith("news-poll")
    reset = no_update if from_poll else 0
    if not store or not store.get("ticker"):
        return hidden, None, True, reset
    state, digest = social_brief.lookup(store["ticker"])
    if state == "pending":
        if from_poll and (n_intervals or 0) >= _NEWS_POLL_MAX:
            return hidden, None, True, reset  # gave up waiting
        # On a poll tick the spinner's already showing -- don't re-send it.
        return shown, no_update if from_poll else _news_loading(), False, reset
    if state != "ready" or social_brief.is_empty(digest):
        return hidden, None, True, reset
    return shown, _news_card(digest), True, reset


@app.callback(
    Output("news-wrap", "style"),
    Output("news-body", "children"),
    Output("news-poll", "disabled"),
    Output("news-poll", "n_intervals"),
    Input("ticker-store", "data"),
    Input("news-poll", "n_intervals"),
)
def update_news(store, n_intervals):
    return _news_outputs(store, n_intervals)


@app.callback(
    Output("news-wrap-2", "style"),
    Output("news-body-2", "children"),
    Output("news-poll-2", "disabled"),
    Output("news-poll-2", "n_intervals"),
    Input("ticker-store-2", "data"),
    Input("news-poll-2", "n_intervals"),
)
def update_news_2(store, n_intervals):
    # Nothing to show until Compare mode has a second ticker.
    if not store and ctx.triggered_id != "ticker-store-2":
        raise PreventUpdate
    return _news_outputs(store, n_intervals)


# Compare mode's second ticker: same KPI tiles, but no second page header
# to also populate (the chart already overlays both tickers on one shared
# header/chart) -- just its own labeled row underneath the primary one.
@app.callback(
    Output("stock-kpi-label-2", "children"),
    Output("stock-kpi-grid-2", "children"),
    Input("ticker-store-2", "data"),
    State("rows-store-2", "data"),  # see update_company_overview
)
def update_company_overview_2(store, rows_store):
    if ctx.triggered_id is None and not store:
        raise PreventUpdate  # empty KPI row, already empty in the layout
    _meta_text, kpi_label, tiles = _company_overview_data(store, rows_store, suffix="-2")
    return kpi_label, tiles


# Fills in the ROIC tile once the SEC lookup (rows-store) lands -- the rest
# of the KPI tiles render as soon as the ticker is known (see
# update_company_overview), without waiting for it -- along with Market Cap,
# P/E, Revenue and Net Margin wherever Yahoo had nothing and SEC does (see
# _kpi_values). Also re-runs whenever the tile grid itself is (re)drawn:
# the grid's own request can be sent before the SEC lookup finishes but
# answered after it, so neither arrival order on its own reliably leaves
# them filled in.
_KPI_SEC_TILES = ("kpi-roic", "kpi-mcap", "kpi-pe", "kpi-revenue", "kpi-margin")


def _kpi_sec_fill(rows_store, store):
    if not store or not rows_store or rows_store.get("ticker") != store.get("ticker"):
        raise PreventUpdate
    try:
        overview = fetch_ticker_overview(store["ticker"])  # cached since the grid was drawn
    except PriceDataError:
        overview = {}
    values = _kpi_values(store["ticker"], overview, rows_store)
    texts = [_roic_text(store, rows_store), values["market_cap"], values["pe"], values["revenue"], values["margin"]]
    if all(t is None for t in texts):
        raise PreventUpdate
    return [t if t is not None else no_update for t in texts]


@app.callback([Output(i, "children") for i in _KPI_SEC_TILES],
              Input("rows-store", "data"), Input("stock-kpi-grid", "children"),
              State("ticker-store", "data"), prevent_initial_call=True)
def update_kpi_roic(rows_store, _tiles, store):
    return _kpi_sec_fill(rows_store, store)


@app.callback([Output(f"{i}-2", "children") for i in _KPI_SEC_TILES],
              Input("rows-store-2", "data"), Input("stock-kpi-grid-2", "children"),
              State("ticker-store-2", "data"), prevent_initial_call=True)
def update_kpi_roic_2(rows_store, _tiles, store):
    return _kpi_sec_fill(rows_store, store)


# Its own callback (not another Output of update_company_overview_2):
# dcf-company-label-2 only exists once build_compare_panels has run, and
# Dash rejects a callback whose Outputs are only partly on the page.
@app.callback(Output("dcf-company-label-2", "children"), Input("rows-store-2", "data"))
def update_dcf_company_label_2(store):
    if not store:
        raise PreventUpdate
    return f"{store['ticker']} — {store.get('title') or store['ticker']}"


# Pulses the live-price dot's halo (see build_price_figure) by directly
# restyling the existing Plotly figure's marker opacity in place, rather
# than round-tripping to the server on a ~1s cadence like the 15s price
# refresh does. Traces are found by name since Volume's presence shifts
# everyone else's index. Silently no-ops on the empty/placeholder figure,
# which has no "_pulse_halo" trace.
app.clientside_callback(
    """
    function(n_intervals) {
        var container = document.getElementById('price-chart');
        // dcc.Graph's own id lands on the wrapper div; the actual Plotly
        // graph div (the one with .data/.layout) is the .js-plotly-plot
        // child inside it.
        var gd = container ? container.querySelector('.js-plotly-plot') : null;
        if (!gd || !gd.data) {
            return window.dash_clientside.no_update;
        }
        // Skip this tick during an active mobile scrub (see custom.js,
        // which sets this flag for the gesture's whole duration and also
        // hides both pulse traces itself) -- restyling mid-gesture would
        // undo that hide, flashing the latest-price dot/halo back to
        // visible for a frame at the far right of the chart while a
        // second, scrub-following dot is showing elsewhere, reading as
        // two dots at once. window.__chartScrubbing is the authoritative
        // signal; the hoverlayer check below is kept as a fallback for
        // desktop's native hover (no flag involved there) but is too
        // easily satisfied to rely on alone during a scrub -- Plotly
        // briefly empties the hoverlayer between successive Fx.hover()
        // calls, and that gap can land on the same tick as this interval.
        if (window.__chartScrubbing) {
            return window.dash_clientside.no_update;
        }
        // Not scrubbing -- _pulse_dot should always be fully opaque here
        // (only a scrub gesture ever hides it). Self-heals the rare case
        // where a server-driven figure refresh (see custom.js's
        // afterplot hook) landed in the small window between a drag's
        // release and its own restyle-back-to-1 actually taking effect,
        // rather than leaving the live dot invisible until the next
        // scrub. Unlike the halo pulse below, not gated on the
        // hoverlayer check -- a genuine native hover never touches this
        // trace's opacity, so there's nothing here for it to clash with.
        var dotIdx = -1;
        for (var j = 0; j < gd.data.length; j++) {
            if (gd.data[j].name === '_pulse_dot') { dotIdx = j; break; }
        }
        if (dotIdx !== -1 && gd._fullData[dotIdx].marker.opacity !== 1) {
            Plotly.restyle(gd, {'marker.opacity': [1]}, [dotIdx]);
        }
        var hoverLayer = gd.querySelector('.hoverlayer');
        if (hoverLayer && hoverLayer.childNodes.length > 0) {
            return window.dash_clientside.no_update;
        }
        var idx = -1;
        for (var i = 0; i < gd.data.length; i++) {
            if (gd.data[i].name === '_pulse_halo') { idx = i; break; }
        }
        if (idx === -1) {
            return window.dash_clientside.no_update;
        }
        var opacity = (n_intervals % 2 === 0) ? 0.55 : 0.12;
        Plotly.restyle(gd, {'marker.opacity': [[opacity]]}, [idx]);
        return '';
    }
    """,
    Output("price-pulse-sink", "children"),
    Input("price-pulse-interval", "n_intervals"),
)


def _table_dataframe(columns, data):
    """Build a pandas DataFrame from a dash_table columns/data pair (the
    same shape the Financials/Top Holdings tables already hold), for one
    sheet of the Excel download below."""
    col_ids = [c["id"] for c in columns]
    col_names = [c["name"] for c in columns]
    return pd.DataFrame([[r.get(cid, "") for cid in col_ids] for r in data], columns=col_names)


_EXCEL_SHEET_NAME_RE = re.compile(r'[\[\]:*?/\\]')


def build_financials_excel(sheets):
    """sheets: ordered [(sheet_name, columns, data), ...] -- one per tab
    currently shown in the Financials nav (or just Top Holdings for a
    fund). Sheets with no rows are skipped. Returns the .xlsx file's raw
    bytes."""
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        wrote_any = False
        for name, columns, data in sheets:
            if not data:
                continue
            df = _table_dataframe(columns, data)
            # Excel sheet names: 31-char limit, and a handful of
            # characters ([]:*?/\) aren't allowed at all.
            safe_name = _EXCEL_SHEET_NAME_RE.sub("", name)[:31]
            df.to_excel(writer, sheet_name=safe_name, index=False)
            wrote_any = True
        if not wrote_any:
            pd.DataFrame().to_excel(writer, sheet_name="Data", index=False)
    return buf.getvalue()


@app.callback(
    Output("download-csv", "data"),
    Input("download-btn", "n_clicks"),
    State("rows-store", "data"),
    State("results-table", "data"),
    State("income-statement-table", "data"),
    State("income-statement-table", "columns"),
    State("balance-sheet-table", "data"),
    State("balance-sheet-table", "columns"),
    State("cash-flow-table", "data"),
    State("cash-flow-table", "columns"),
    State("holdings-table", "data"),
    State("holdings-table", "columns"),
    prevent_initial_call=True,
)
def download(_n_clicks, store, growth_data, is_data, is_columns, bs_data, bs_columns,
              cf_data, cf_columns, holdings_data, holdings_columns):
    if not store:
        return None
    # ETFs/funds only ever populate the holdings table (see
    # _run_etf_lookup), never the financials tables, so that alone tells
    # us which workbook shape to build.
    if holdings_data:
        sheets = [("Top Holdings", holdings_columns, holdings_data)]
    else:
        sheets = [
            ("Growth Rates", DISPLAY_COLUMNS, growth_data),
            ("Income Statement", is_columns, is_data),
            ("Balance Sheet", bs_columns, bs_data),
            ("Cash Flow Statement", cf_columns, cf_data),
        ]
    xlsx_bytes = build_financials_excel(sheets)
    filename = f"{store['ticker']}_financials.xlsx"
    return dcc.send_bytes(xlsx_bytes, filename)


@app.callback(
    Output("download-csv-2", "data"),
    Input("download-btn-2", "n_clicks"),
    State("rows-store-2", "data"),
    State("results-table-2", "data"),
    State("income-statement-table-2", "data"),
    State("income-statement-table-2", "columns"),
    State("balance-sheet-table-2", "data"),
    State("balance-sheet-table-2", "columns"),
    State("cash-flow-table-2", "data"),
    State("cash-flow-table-2", "columns"),
    State("holdings-table-2", "data"),
    State("holdings-table-2", "columns"),
    prevent_initial_call=True,
)
def download_2(_n_clicks, store, growth_data, is_data, is_columns, bs_data, bs_columns,
                cf_data, cf_columns, holdings_data, holdings_columns):
    if not store:
        return None
    if holdings_data:
        sheets = [("Top Holdings", holdings_columns, holdings_data)]
    else:
        sheets = [
            ("Growth Rates", DISPLAY_COLUMNS, growth_data),
            ("Income Statement", is_columns, is_data),
            ("Balance Sheet", bs_columns, bs_data),
            ("Cash Flow Statement", cf_columns, cf_data),
        ]
    xlsx_bytes = build_financials_excel(sheets)
    filename = f"{store['ticker']}_financials.xlsx"
    return dcc.send_bytes(xlsx_bytes, filename)


def _dcf_money(v):
    return f"${v:,.1f}M" if v is not None else "—"


def _dcf_per_share(v):
    return f"${v:,.2f}" if v is not None else "—"


def _run_dcf(base_fcf, growth_rate, terminal_growth, discount_rate, years, net_debt, shares_out, current_price):
    """Shared by update_dcf's two triggers (auto-populated defaults, and
    the Calculate button) so both go through identical math/formatting.
    Returns (data, columns, summary, fair_value_per_share) -- the last one
    unformatted (float or None) for build_dcf_banner to use directly."""
    if any(v is None for v in (base_fcf, growth_rate, terminal_growth, discount_rate, years)):
        return [], [{"name": "Line Item", "id": "line"}], [
            {"metric": "Status", "value": "Enter the inputs on the left and click Calculate."},
        ], None
    try:
        result = compute_dcf(base_fcf, growth_rate, terminal_growth, discount_rate, years,
                              net_debt or 0, shares_out or 0)
    except (ValueError, ZeroDivisionError) as e:
        return [], [{"name": "Line Item", "id": "line"}], [{"metric": "Error", "value": str(e)}], None

    columns = [{"name": "Line Item", "id": "line"}] + [
        {"name": label, "id": col_id} for col_id, label in result["year_columns"]
    ]
    data = [
        {"line": "Projected FCF ($M)", **{k: f"{v:,.1f}" for k, v in result["fcf_row"].items()}},
        {"line": "Discount Factor", **{k: f"{v:.3f}" for k, v in result["discount_row"].items()}},
        {"line": "Present Value ($M)", **{k: f"{v:,.1f}" for k, v in result["pv_row"].items()}},
    ]

    fair_value = result["fair_value_per_share"]
    upside = (fair_value / current_price - 1) * 100 if fair_value and current_price else None

    summary = [
        {"metric": "Terminal Value ($M)", "value": _dcf_money(result["terminal_value"])},
        {"metric": "PV of Terminal Value ($M)", "value": _dcf_money(result["pv_terminal"])},
        {"metric": "Enterprise Value ($M)", "value": _dcf_money(result["enterprise_value"])},
        {"metric": "Less: Net Debt ($M)", "value": _dcf_money(net_debt)},
        {"metric": "Equity Value ($M)", "value": _dcf_money(result["equity_value"])},
        {"metric": "Diluted Shares Out. (M)", "value": f"{shares_out:,.1f}" if shares_out else "—"},
        {"metric": "Fair Value / Share", "value": _dcf_per_share(fair_value)},
        {"metric": "Current Price", "value": _dcf_per_share(current_price)},
        {"metric": "Upside / (Downside)", "value": f"{upside:+.1f}%" if upside is not None else "—"},
    ]
    return data, columns, summary, fair_value


_DCF_FIELD_NAMES = [field for field, _label in _DCF_INPUT_FIELDS]


# One callback handles both ways the DCF table gets (re)computed --
# defaults auto-populating after a new company loads, and the Calculate
# button -- rather than two callbacks that would otherwise race: an
# auto-populate callback writing dcf-*.value and a separate calculate
# callback reading those same fields as State have no guaranteed order
# when both fire off the same trigger (see clear_position_filters above,
# which hit exactly this). Here there's only one trigger's values in play
# at a time -- the freshly-fetched defaults dict, or the current input
# State -- so there's nothing to race.
@app.callback(
    [Output(f"dcf-{field}", "value") for field in _DCF_FIELD_NAMES]
    + [Output("dcf-table", "data"), Output("dcf-table", "columns"), Output("dcf-summary-table", "data"),
       Output("dcf-banner", "children"), Output("dcf-chart-store", "data")],
    Input("dcf-defaults-store", "data"),
    Input("calculate-dcf-btn", "n_clicks"),
    Input("dcf-price-refresh", "n_intervals"),
    Input("theme-store", "data"),
    Input("viewport-is-mobile", "data"),
    [State(f"dcf-{field}", "value") for field in _DCF_FIELD_NAMES],
    prevent_initial_call=True,
)
def update_dcf(defaults, _n_clicks, _n_intervals, theme, mobile, *current_values):
    if ctx.triggered_id == "dcf-defaults-store":
        if not defaults:
            raise PreventUpdate
        values = tuple(defaults.get(field) for field in _DCF_FIELD_NAMES)
        input_outputs = values
    else:
        values = current_values
        input_outputs = (no_update,) * len(_DCF_FIELD_NAMES)

    field_values = dict(zip(_DCF_FIELD_NAMES, values))

    if ctx.triggered_id == "dcf-price-refresh":
        ticker = (defaults or {}).get("ticker")
        if not ticker:
            raise PreventUpdate
        try:
            price_df = fetch_price_history(ticker, "1D")
            field_values["current_price"] = round(float(price_df["Close"].iloc[-1]), 2)
        except Exception:
            raise PreventUpdate
        input_outputs = tuple(
            field_values["current_price"] if field == "current_price" else no_update
            for field in _DCF_FIELD_NAMES
        )

    data, columns, summary, fair_value = _run_dcf(
        field_values["base_fcf"], field_values["growth_rate"], field_values["terminal_growth"],
        field_values["discount_rate"], field_values["years"], field_values["net_debt"],
        field_values["shares_out"], field_values["current_price"],
    )

    # ticker/title/historical/base_revenue aren't editable DCF inputs, so
    # they don't have their own dcf-*.value fields -- read straight from
    # the defaults dict, which Dash always passes the current value of
    # regardless of which Input actually triggered this call.
    defaults = defaults or {}
    banner = build_dcf_banner(
        defaults.get("ticker") or "—", defaults.get("title") or "", fair_value,
        field_values["current_price"], field_values["growth_rate"],
        field_values["discount_rate"], field_values["terminal_growth"],
    )
    chart = build_dcf_chart(
        defaults.get("historical") or [], defaults.get("base_revenue"),
        field_values["base_fcf"], field_values["growth_rate"], field_values["years"],
        theme=theme, mobile=mobile,
    )

    return (*input_outputs, data, columns, summary, banner, chart)


@app.callback(
    [Output(f"dcf-{field}-2", "value") for field in _DCF_FIELD_NAMES]
    + [Output("dcf-table-2", "data"), Output("dcf-table-2", "columns"), Output("dcf-summary-table-2", "data"),
       Output("dcf-banner-2", "children"), Output("dcf-chart-store-2", "data")],
    Input("dcf-defaults-store-2", "data"),
    Input("calculate-dcf-btn-2", "n_clicks"),
    Input("dcf-price-refresh-2", "n_intervals"),
    Input("theme-store", "data"),
    Input("viewport-is-mobile", "data"),
    [State(f"dcf-{field}-2", "value") for field in _DCF_FIELD_NAMES],
    prevent_initial_call=True,
)
def update_dcf_2(defaults, _n_clicks, _n_intervals, theme, mobile, *current_values):
    # No second ticker loaded: nothing to value. This also fired on the
    # Companies panel's first render despite prevent_initial_call (theme/
    # viewport stores), building a hidden DCF chart from empty inputs.
    if not defaults:
        raise PreventUpdate
    if ctx.triggered_id == "dcf-defaults-store-2":
        values = tuple(defaults.get(field) for field in _DCF_FIELD_NAMES)
        input_outputs = values
    else:
        values = current_values
        input_outputs = (no_update,) * len(_DCF_FIELD_NAMES)

    field_values = dict(zip(_DCF_FIELD_NAMES, values))

    if ctx.triggered_id == "dcf-price-refresh-2":
        ticker = (defaults or {}).get("ticker")
        if not ticker:
            raise PreventUpdate
        try:
            price_df = fetch_price_history(ticker, "1D")
            field_values["current_price"] = round(float(price_df["Close"].iloc[-1]), 2)
        except Exception:
            raise PreventUpdate
        input_outputs = tuple(
            field_values["current_price"] if field == "current_price" else no_update
            for field in _DCF_FIELD_NAMES
        )

    data, columns, summary, fair_value = _run_dcf(
        field_values["base_fcf"], field_values["growth_rate"], field_values["terminal_growth"],
        field_values["discount_rate"], field_values["years"], field_values["net_debt"],
        field_values["shares_out"], field_values["current_price"],
    )

    defaults = defaults or {}
    banner = build_dcf_banner(
        defaults.get("ticker") or "—", defaults.get("title") or "", fair_value,
        field_values["current_price"], field_values["growth_rate"],
        field_values["discount_rate"], field_values["terminal_growth"],
    )
    chart = build_dcf_chart(
        defaults.get("historical") or [], defaults.get("base_revenue"),
        field_values["base_fcf"], field_values["growth_rate"], field_values["years"],
        theme=theme, mobile=mobile,
    )

    return (*input_outputs, data, columns, summary, banner, chart)


def _valuation_open(n_clicks):
    """Valuation starts collapsed, and each click of valuation-toggle flips it."""
    return (n_clicks or 0) % 2 == 1


def _dcf_chart_view(figure, n_clicks, suffix):
    """The DCF chart, built only while the Valuation section is open --
    see dcf_chart_column in _financials_valuation_blocks."""
    if not _valuation_open(n_clicks) or not figure:
        return None
    return dcc.Graph(id=f"dcf-chart{suffix}", figure=figure, config={"displayModeBar": False})


@app.callback(
    Output("dcf-chart-holder", "children"),
    Input("dcf-chart-store", "data"),
    Input("valuation-toggle", "n_clicks"),
)
def update_dcf_chart_view(figure, n_clicks):
    return _dcf_chart_view(figure, n_clicks, "")


@app.callback(
    Output("dcf-chart-holder-2", "children"),
    Input("dcf-chart-store-2", "data"),
    Input("valuation-toggle", "n_clicks"),
)
def update_dcf_chart_view_2(figure, n_clicks):
    return _dcf_chart_view(figure, n_clicks, "-2")


# Shows/hides the Valuation section's body (everything under its heading)
# -- see valuation-toggle. Clientside since it's only a style flip, with
# the same open/closed rule as _valuation_open. Compare mode's second
# panel gets its own callback since it's built lazily (see
# build_compare_panels), and Dash rejects a callback whose Outputs are
# only partly on the page.
app.clientside_callback(
    """
    function(nClicks) {
        const open = (nClicks || 0) % 2 === 1;
        return [open ? {} : {display: "none"}, open ? "\u2212" : "+",
                open ? "Hide valuation" : "Show valuation"];
    }
    """,
    Output("dcf-body", "style"),
    Output("valuation-toggle", "children"),
    Output("valuation-toggle", "title"),
    Input("valuation-toggle", "n_clicks"),
)
app.clientside_callback(
    """
    function(nClicks) {
        return (nClicks || 0) % 2 === 1 ? {} : {display: "none"};
    }
    """,
    Output("dcf-body-2", "style"),
    Input("valuation-toggle", "n_clicks"),
)


def _all_positions_row_to_record(r, companies):
    return {
        "issuer": r["issuer"],
        "shares_m": r["shares_m"],
        "prev_shares_m": r["prev_shares_m"],
        "delta_shares_pct": r["delta_shares_pct"],
        "delta_shares_value_m": r["delta_shares_value_m"],
        "share_price": r["share_price"],
        "prev_share_price": r["prev_share_price"],
        "value_m": r["value_m"],
        "prev_value_m": r["prev_value_m"],
        "delta_value_pct": r["delta_value_pct"],
        "portfolio_pct": r["portfolio_pct"],
        "prev_portfolio_pct": r["prev_portfolio_pct"],
        "delta_pct": r["delta_pct"],
        # See _manager_row_to_record's matching comment.
        "resolved_ticker": resolve_ticker_for_security(r["issuer"], companies) or "",
    }


_MAX_CANDIDATES_SHOWN = 30
_CANDIDATE_BTN_STYLE = {
    "display": "block",
    "width": "100%",
    "textAlign": "left",
    "padding": "8px 12px",
    "border": "1px solid var(--border)",
    "borderRadius": "6px",
    "backgroundColor": "var(--card-bg)",
    "color": "var(--text)",
    "marginBottom": "4px",
    "cursor": "pointer",
    "fontSize": "13px",
}


def _render_candidates(candidates, query):
    if not candidates:
        return None
    shown = candidates[:_MAX_CANDIDATES_SHOWN]
    buttons = [
        html.Button(
            f"{c['name']}  (CIK {c['cik']})",
            id={"type": "manager-candidate", "cik": c["cik"]},
            n_clicks=0,
            style=_CANDIDATE_BTN_STYLE,
        )
        for c in shown
    ]
    note = []
    if len(candidates) > _MAX_CANDIDATES_SHOWN:
        note = [html.P(f"Showing the first {_MAX_CANDIDATES_SHOWN} of {len(candidates)} matches — "
                        "refine your search to narrow it down.",
                        style={"color": "var(--body-text)", "fontSize": "12px"})]
    return html.Div(
        style={"maxWidth": "520px", "marginTop": "8px"},
        children=buttons + note,
    )


@app.callback(
    Output("top-buys-table-container", "children"),
    Output("top-buys-note", "children"),
    Input("top-buys-sort", "value"),
    State("top-buys-records", "data"),
    prevent_initial_call=True,
)
def sort_top_buys(sort_key, records):
    if sort_key not in _TOP_BUYS_SORTS:
        sort_key = "conviction"
    _label, note, _list_key = _TOP_BUYS_SORTS[sort_key]
    return _top_buys_strip((records or {}).get(sort_key, []), show_filed=sort_key == "newest"), note


_EMPTY_BAR_LIST = _build_delta_bar_list([], True)


_MANAGER_NAME_STYLE = {"fontSize": "28px", "fontWeight": "600", "letterSpacing": "-0.02em", "lineHeight": "1.2",
                       "margin": "6px 0", "color": _HEADER_TEXT_COLOR}


def _manager_found_status(name, result):
    """The manager card's top-left once a lookup succeeds."""
    # Past quarters' comparisons don't carry a filing date.
    filed = result.get("latest_filing_date")
    when = (f"Filed {_quarter_end_label(filed)}" if filed
            else f"Quarter ended {_quarter_end_label(result['latest_period'])}")
    held = sum(1 for r in result["all_positions"] if r.get("shares_m"))
    count = f"{held:,}{'+' if result.get('positions_truncated') else ''} position{'' if held == 1 else 's'}"
    small = {"fontSize": "13px", "color": "var(--body-text)"}
    return [html.Div(f"Manager · CIK {int(result['cik']):010d}", style=small),
            html.Div(name, style=_MANAGER_NAME_STYLE),
            html.Div(f"{when} · {count}", style=small)]


@app.callback(
    Output("manager-status-msg", "children"),
    Output("increases-table-container", "children"),
    Output("decreases-table-container", "children"),
    Output("all-positions-table", "data"),
    Output("manager-candidates", "children"),
    Output("manager-suggestions", "children", allow_duplicate=True),
    Output("all-positions-full", "data"),
    Output("all-positions-visible-count", "data"),
    Output("download-positions-btn", "disabled"),
    Output("manager-positions-meta", "data"),
    Output("manager-summary-tiles", "children"),
    Output("manager-input", "value", allow_duplicate=True),
    Output("suppress-next-manager-suggestions", "data", allow_duplicate=True),
    Input("manager-input", "n_submit"),
    # The page's URL (see "URL routing"). Loading its manager here, rather
    # than in a callback of its own, keeps the page load to one lookup.
    Input("route", "data"),
    State("manager-input", "value"),
    # This callback's own "manager-suggestions" output is itself declared
    # allow_duplicate=True (update_manager_suggestions owns it primarily),
    # so plain prevent_initial_call=False isn't allowed here -- Dash can't
    # guarantee firing order between duplicate-output callbacks on the
    # initial page load otherwise. "initial_duplicate" is its documented
    # opt-in for "fire on load anyway."
    prevent_initial_call="initial_duplicate",
)
def generate_manager(n_submit, route, query):
    if ctx.triggered_id == "manager-input" and n_submit:
        return (*_manager_search_outputs(query), no_update, no_update)
    route = route or {}
    is_manager_route = route.get("view") == "manager" and route.get("load")
    if not is_manager_route and not route.get("initial", True):
        raise PreventUpdate  # back/forward to something else
    cik = seo_pages.manager_cik(route["id"]) if is_manager_route and route.get("id") else None
    if cik is None:
        # value/suppress only when going back to the default from another manager.
        return (*_manager_search_outputs(_DEFAULT_MANAGER),
                *((_DEFAULT_MANAGER, True) if is_manager_route else (no_update, no_update)))
    outputs = _manager_search_outputs(cik=cik)
    name = (outputs[9] or {}).get("name")
    return (*outputs, *((name, True) if name else (no_update, no_update)))


def _manager_search_outputs(query=None, cik=None):
    """generate_manager's results for a manager name, or for a CIK."""
    if cik is not None:
        query = f"CIK {cik}"
    if not query or not query.strip():
        return ("Enter an investment manager name.", _EMPTY_BAR_LIST, _EMPTY_BAR_LIST, [], None, None, [],
                _POSITIONS_PAGE_SIZE, True, None, [])

    try:
        result = (fetch_manager_comparison_by_cik(cik, session=_session) if cik is not None
                  else fetch_manager_comparison(query, session=_session))
    except ManagerLookupError as e:
        if e.candidates:
            return (str(e), _EMPTY_BAR_LIST, _EMPTY_BAR_LIST, [], _render_candidates(e.candidates, query), None,
                    [], _POSITIONS_PAGE_SIZE, True, None, [])
        return (str(e), _EMPTY_BAR_LIST, _EMPTY_BAR_LIST, [], None, None, [],
                _POSITIONS_PAGE_SIZE, True, None, [])
    except FilingDataError as e:
        return (f"{query}: {e}", _EMPTY_BAR_LIST, _EMPTY_BAR_LIST, [], None, None, [],
                _POSITIONS_PAGE_SIZE, True, None, [])
    except requests.RequestException as e:
        return (f"Network error talking to SEC EDGAR: {e}", _EMPTY_BAR_LIST, _EMPTY_BAR_LIST, [], None, None,
                [], _POSITIONS_PAGE_SIZE, True, None, [])

    status = _manager_found_status(result["resolved_name"], result)
    companies = load_ticker_map(_session)
    increases = [_manager_row_to_record(r, companies) for r in result["top_increases"]]
    decreases = [_manager_row_to_record(r, companies) for r in result["top_decreases"]]
    all_positions = [_all_positions_row_to_record(r, companies) for r in result["all_positions"]]
    meta = {"cik": result["cik"], "name": result["resolved_name"], **_manager_route(result["cik"]),
            "truncated": result.get("positions_truncated", False),
            "latest_period": result["latest_period"], "period": result["latest_period"]}
    return (status, _build_delta_bar_list(increases, True), _build_delta_bar_list(decreases, False),
            all_positions[:_POSITIONS_PAGE_SIZE], None, None,
            all_positions, min(_POSITIONS_PAGE_SIZE, len(all_positions)), not all_positions, meta,
            _manager_summary_tiles(all_positions, result))


@app.callback(
    Output("manager-status-msg", "children", allow_duplicate=True),
    Output("increases-table-container", "children", allow_duplicate=True),
    Output("decreases-table-container", "children", allow_duplicate=True),
    Output("all-positions-table", "data", allow_duplicate=True),
    Output("manager-candidates", "children", allow_duplicate=True),
    Output("manager-suggestions", "children", allow_duplicate=True),
    Output("manager-input", "value", allow_duplicate=True),
    Output("suppress-next-manager-suggestions", "data", allow_duplicate=True),
    Output("all-positions-full", "data", allow_duplicate=True),
    Output("all-positions-visible-count", "data", allow_duplicate=True),
    Output("download-positions-btn", "disabled", allow_duplicate=True),
    Output("manager-positions-meta", "data", allow_duplicate=True),
    Output("manager-summary-tiles", "children", allow_duplicate=True),
    Output("scroll-to-lookup-trigger", "data", allow_duplicate=True),
    Input({"type": "manager-candidate", "cik": ALL}, "n_clicks"),
    Input({"type": "manager-suggestion", "cik": ALL}, "n_clicks"),
    Input({"type": "top-buy-manager-link", "cik": ALL, "idx": ALL}, "n_clicks"),
    # A sidebar watchlist manager row (key is the CIK) --
    # select_global_search_result switches to the Managers view alongside.
    Input({"type": "watchlist-item", "kind": "manager", "key": ALL}, "n_clicks"),
    # A fund link in the Portfolio view (key is the CIK), same as above.
    Input({"type": "pf-link", "kind": "manager", "key": ALL, "idx": ALL}, "n_clicks"),
    # A fund's name in a Highlights or Top Buys card (HTML -- see
    # _cards_block -- so custom.js reports the click here).
    Input("hl-link-click", "data"),
    prevent_initial_call=True,
)
def select_manager_candidate(candidate_clicks, suggestion_clicks, top_buy_manager_clicks, _watchlist_clicks,
                             _pf_link_clicks, card_click):
    triggered = ctx.triggered_id
    if triggered == "hl-link-click":
        # A ticker is select_global_search_result's; only funds here.
        if not card_click or card_click.get("kind") != "manager" or not card_click.get("key"):
            raise PreventUpdate
        key = str(card_click["key"])
        cik = int(key) if key.isdigit() else key
    elif triggered and triggered["type"] in ("watchlist-item", "pf-link"):
        if not ctx.triggered[0]["value"]:
            raise PreventUpdate  # fires with all-zero clicks whenever the watchlist re-renders
        cik = triggered["key"]
    elif not any(candidate_clicks) and not any(suggestion_clicks) and not any(top_buy_manager_clicks):
        raise PreventUpdate  # fires with all-zero clicks whenever a button/card list re-renders
    else:
        cik = triggered["cik"]
    # A card's manager name sits above the lookup section, so on mobile
    # scroll down to where the result lands (same as a top-search pick).
    scroll = ("manager" if triggered == "hl-link-click" or triggered["type"] == "top-buy-manager-link"
              else no_update)

    try:
        result = fetch_manager_comparison_by_cik(cik, session=_session)
    except FilingDataError as e:
        return (f"CIK {cik}: {e}", _EMPTY_BAR_LIST, _EMPTY_BAR_LIST, [], None, None, no_update, no_update,
                [], _POSITIONS_PAGE_SIZE, True, None, [], scroll)
    except requests.RequestException as e:
        return (f"Network error talking to SEC EDGAR: {e}", _EMPTY_BAR_LIST, _EMPTY_BAR_LIST, [], None, None,
                no_update, no_update, [], _POSITIONS_PAGE_SIZE, True, None, [], scroll)

    status = _manager_found_status(result["resolved_name"], result)
    companies = load_ticker_map(_session)
    increases = [_manager_row_to_record(r, companies) for r in result["top_increases"]]
    decreases = [_manager_row_to_record(r, companies) for r in result["top_decreases"]]
    all_positions = [_all_positions_row_to_record(r, companies) for r in result["all_positions"]]
    meta = {"cik": result["cik"], "name": result["resolved_name"], **_manager_route(result["cik"]),
            "truncated": result.get("positions_truncated", False),
            "latest_period": result["latest_period"], "period": result["latest_period"]}
    # Setting manager-input's value below re-triggers update_manager_suggestions
    # (it watches that same value) — this flag tells that callback to skip
    # showing a dropdown for this one programmatic change, not real typing.
    return (status, _build_delta_bar_list(increases, True), _build_delta_bar_list(decreases, False),
            all_positions[:_POSITIONS_PAGE_SIZE], None, None,
            result["resolved_name"], True,
            all_positions, min(_POSITIONS_PAGE_SIZE, len(all_positions)), not all_positions, meta,
            _manager_summary_tiles(all_positions, result), scroll)


def _quarter_option_label(iso):
    """"2025-12-31" -> "Q4 2025 (Dec 31)"."""
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso
    return f"Q{(d.month - 1) // 3 + 1} {d.year} ({d:%b} {d.day})"


_MANAGER_QUARTERS_BACK = 8


# The quarter dropdown follows whichever manager is loaded: their latest
# quarter and the seven before it, with the one on screen selected.
@app.callback(
    Output("manager-quarter", "options"),
    Output("manager-quarter", "value"),
    Input("manager-positions-meta", "data"),
)
def sync_manager_quarter_options(meta):
    if not meta or not meta.get("latest_period"):
        return [], None
    options = [{"label": _quarter_option_label(q), "value": q}
               for q in quarter_ends_back(meta["latest_period"], _MANAGER_QUARTERS_BACK)]
    return options, meta.get("period") or meta["latest_period"]


# Picking a quarter reloads the same results area for that quarter vs the
# one before it. Its latest quarter goes through the usual path (the
# top-managers snapshot, when the manager's in it); an earlier one is a live
# SEC fetch the first time (~1s, ~15s for the very largest filers), then
# cached -- see thirteenf.fetch_manager_comparison_for_period.
@app.callback(
    Output("manager-status-msg", "children", allow_duplicate=True),
    Output("increases-table-container", "children", allow_duplicate=True),
    Output("decreases-table-container", "children", allow_duplicate=True),
    Output("all-positions-table", "data", allow_duplicate=True),
    Output("all-positions-full", "data", allow_duplicate=True),
    Output("all-positions-visible-count", "data", allow_duplicate=True),
    Output("download-positions-btn", "disabled", allow_duplicate=True),
    Output("manager-positions-meta", "data", allow_duplicate=True),
    Output("manager-summary-tiles", "children", allow_duplicate=True),
    Output("manager-quarter", "value", allow_duplicate=True),
    Input("manager-quarter", "value"),
    State("manager-positions-meta", "data"),
    prevent_initial_call=True,
)
def load_manager_quarter(period, meta):
    # sync_manager_quarter_options setting the value for a freshly loaded
    # manager lands here too -- that quarter is already on screen.
    if not period or not meta or period == meta.get("period"):
        raise PreventUpdate
    try:
        if period == meta.get("latest_period"):
            result = fetch_manager_comparison_by_cik(meta["cik"], session=_session)
        else:
            result = fetch_manager_comparison_for_period(meta["cik"], period, session=_session)
    except (FilingDataError, requests.RequestException) as e:
        # Leave the current quarter's results up, and the dropdown on it.
        status = (f"{_quarter_option_label(period)}: {e} Still showing "
                  f"{_quarter_option_label(meta.get('period'))}.")
        return (status, *[no_update] * 8, meta.get("period"))

    # meta's name, not the result's: the snapshot and the raw filings
    # capitalize some names differently ("BERKSHIRE HATHAWAY INC" vs
    # "Berkshire Hathaway Inc"), which read as a different manager.
    status = _manager_found_status(meta.get("name") or result["resolved_name"], result)
    companies = load_ticker_map(_session)
    increases = [_manager_row_to_record(r, companies) for r in result["top_increases"]]
    decreases = [_manager_row_to_record(r, companies) for r in result["top_decreases"]]
    all_positions = [_all_positions_row_to_record(r, companies) for r in result["all_positions"]]
    new_meta = {**meta, "truncated": result.get("positions_truncated", False), "period": period}
    return (status, _build_delta_bar_list(increases, True), _build_delta_bar_list(decreases, False),
            all_positions[:_POSITIONS_PAGE_SIZE], all_positions,
            min(_POSITIONS_PAGE_SIZE, len(all_positions)), not all_positions, new_meta,
            _manager_summary_tiles(all_positions, result), no_update)


# "Top Buys (Q4 2025)" etc. -- names the quarter on screen, the latest one
# included; plain "Top Buys" only until a manager has loaded.
app.clientside_callback(
    """
    function(period) {
        let suffix = "";
        if (period) {
            const parts = period.split("-").map(Number);
            suffix = " (Q" + (Math.floor((parts[1] - 1) / 3) + 1) + " " + parts[0] + ")";
        }
        return ["Top Buys" + suffix, "Top Sells" + suffix];
    }
    """,
    Output("manager-increases-heading", "children"),
    Output("manager-decreases-heading", "children"),
    Input("manager-quarter", "value"),
)


@app.callback(
    Output("download-positions-csv", "data"),
    Input("download-positions-btn", "n_clicks"),
    State("all-positions-full", "data"),
    State("manager-input", "value"),
    State("manager-positions-meta", "data"),
    prevent_initial_call=True,
)
def download_positions(_n_clicks, all_positions, manager_name, positions_meta):
    # Always the complete unfiltered position list (all-positions-full),
    # not whatever's currently scrolled into the table or narrowed by the
    # active filter chip -- a predictable "export everything" rather than
    # needing to reconcile against filter/scroll state.
    #
    # For a mega-manager the precomputed snapshot only kept the top
    # _MAX_SNAPSHOT_POSITIONS positions (see thirteenf.build_top_managers)
    # -- all_positions here would silently be an incomplete export, so a
    # truncated manager gets one real live fetch for the actual complete
    # list instead. Every other manager still exports the already-loaded
    # data with no extra fetch.
    past_quarter = bool(positions_meta and positions_meta.get("period")
                        and positions_meta["period"] != positions_meta.get("latest_period"))
    if positions_meta and positions_meta.get("truncated"):
        try:
            if past_quarter:
                result = fetch_manager_comparison_for_period(
                    positions_meta["cik"], positions_meta["period"], session=_session, full=True)
            else:
                result = fetch_manager_comparison_by_cik(
                    positions_meta["cik"], session=_session, skip_snapshot=True)
        except (FilingDataError, requests.RequestException):
            pass  # fall back to the capped list below rather than failing the download
        else:
            all_positions = [_all_positions_row_to_record(r, load_ticker_map(_session))
                              for r in result["all_positions"]]
    if not all_positions:
        return None
    csv_bytes = _table_dataframe(ALL_POSITIONS_COLUMNS, all_positions).to_csv(index=False).encode("utf-8")
    safe_name = re.sub(r"[^A-Za-z0-9]+", "_", manager_name or "manager").strip("_")
    suffix = f"_{positions_meta['period']}" if past_quarter else ""
    return dcc.send_bytes(csv_bytes, f"{safe_name}{suffix}_all_positions.csv")


# Manager search hits SEC's live endpoint per query (unlike the company
# search's instant local ticker-list scan), so firing on every keystroke
# would queue a request per character and let stale ones pile up ahead of
# whatever the user actually meant to search. This clientside callback
# debounces: it waits 400ms after typing stops before writing to the store
# that actually drives the search, using dash_clientside.set_props for the
# delayed part since a clientside callback must return synchronously.
app.clientside_callback(
    """
    function(value) {
        if (window.__managerSearchTimer) {
            clearTimeout(window.__managerSearchTimer);
        }
        window.__managerSearchTimer = setTimeout(function() {
            window.dash_clientside.set_props("manager-search-debounced", {data: value});
        }, 400);
        return window.dash_clientside.no_update;
    }
    """,
    Output("manager-search-debounced", "data"),
    Input("manager-input", "value"),
)


@app.callback(
    Output("manager-suggestions", "children"),
    Output("suppress-next-manager-suggestions", "data"),
    Input("manager-search-debounced", "data"),
    State("suppress-next-manager-suggestions", "data"),
    prevent_initial_call=True,
)
def update_manager_suggestions(query, suppress):
    if suppress:
        return None, False
    if not query or len(query.strip()) < 2:
        return None, False
    try:
        matches = search_managers(query, _session, limit=8)
    except requests.RequestException:
        return None, False  # a transient SEC hiccup shouldn't break typing
    if not matches:
        return None, False

    dropdown = html.Div(
        [
            html.Button(
                m["name"],
                id={"type": "manager-suggestion", "cik": m["cik"]},
                n_clicks=0,
                style=_SUGGESTION_ROW_STYLE,
            )
            for m in matches
        ],
        style=_SUGGESTIONS_CARD_STYLE,
    )
    return dropdown, False


# Infinite scroll for the All Equity Positions table: rather than send
# every holding to the table at once (slow to render/scroll for managers
# with hundreds or thousands of positions), only a growing prefix of the
# full result is ever in the table's own data prop. This clientside
# callback polls the table's scroll container every 400ms (a poll, rather
# than a scroll-event listener, is used deliberately — a listener attached
# directly to dash_table's internal div can go stale if React re-renders
# and replaces that div) and grows the visible count once the user nears
# the bottom.
app.clientside_callback(
    """
    function(_n_intervals, visibleCount, fullData) {
        if (!fullData || !fullData.length || visibleCount >= fullData.length) {
            return window.dash_clientside.no_update;
        }
        // fixed_rows renders a separate (non-scrolling) container for the
        // pinned header alongside the actual scrollable body, both
        // matching this class prefix — pick whichever one truly overflows
        // rather than assuming which index is which.
        var candidates = document.querySelectorAll(
            '#all-positions-table [class*="dt-table-container__row"]'
        );
        var container = null;
        for (var i = 0; i < candidates.length; i++) {
            if (candidates[i].scrollHeight > candidates[i].clientHeight) {
                container = candidates[i];
                break;
            }
        }
        if (!container) {
            return window.dash_clientside.no_update;
        }
        var nearBottom = (container.scrollTop + container.clientHeight) >= (container.scrollHeight - 80);
        if (nearBottom) {
            return Math.min(visibleCount + %(page_size)d, fullData.length);
        }
        return window.dash_clientside.no_update;
    }
    """
    % {"page_size": _POSITIONS_PAGE_SIZE},
    Output("all-positions-visible-count", "data", allow_duplicate=True),
    Input("scroll-poll-interval", "n_intervals"),
    State("all-positions-visible-count", "data"),
    State("all-positions-full", "data"),
    prevent_initial_call=True,
)
# Chip click: sets the active filter key, resets the visible-row window
# back to one page (so "showing 100 of N" stays meaningful for a fresh
# filter instead of continuing from whatever scroll position it was at),
# and restyles all five chips. Clientside for instant feedback, same as
# the sidebar nav above.
app.clientside_callback(
    """
    function(nAll, nNew, nAdded, nTrimmed, nBig) {
        if (!nAll && !nNew && !nAdded && !nTrimmed && !nBig) {
            return Array(7).fill(window.dash_clientside.no_update);
        }
        var key = window.dash_clientside.callback_context.triggered_id.replace("chip-", "");
        var chipStyle = function(active) {
            return {
                fontSize: "12px", padding: "5px 10px", borderRadius: "999px", cursor: "pointer",
                whiteSpace: "nowrap",
                border: "1px solid " + (active ? "var(--up)" : "var(--border)"),
                backgroundColor: active ? "rgba(76,195,138,0.12)" : "transparent",
                color: active ? "var(--up)" : "var(--body-text)",
            };
        };
        return [
            key, %(page_size)d,
            chipStyle(key === "all"), chipStyle(key === "new"), chipStyle(key === "added"),
            chipStyle(key === "trimmed"), chipStyle(key === "big"),
        ];
    }
    """ % {"page_size": _POSITIONS_PAGE_SIZE},
    Output("position-filter-chip", "data"),
    Output("all-positions-visible-count", "data", allow_duplicate=True),
    Output("chip-all", "style"),
    Output("chip-new", "style"),
    Output("chip-added", "style"),
    Output("chip-trimmed", "style"),
    Output("chip-big", "style"),
    Input("chip-all", "n_clicks"),
    Input("chip-new", "n_clicks"),
    Input("chip-added", "n_clicks"),
    Input("chip-trimmed", "n_clicks"),
    Input("chip-big", "n_clicks"),
    prevent_initial_call=True,
)

# Mobile only: freeze the Security column so names stay in view while
# swiping across the numbers (custom.css also narrows it to half the
# screen there). Not on desktop -- every column already fits, and
# DataTable's fixed_columns squeezes the table into a 500px box unless
# its widths are all pinned.
app.clientside_callback(
    """
    function(isMobile) {
        return isMobile ? {headers: true, data: 1} : {headers: false, data: 0};
    }
    """,
    Output("all-positions-table", "fixed_columns"),
    Input("viewport-is-mobile", "data"),
)


# Filters by the active chip, sorts (custom — see below), and slices the
# full result down to the currently-visible prefix, in that order. Chip and
# sort are read as State rather than Input here: a chip click reaches this
# callback indirectly, through the chip-click callback above resetting
# all-positions-visible-count, so a scroll or a sort click always re-applies
# whatever chip is currently active without this callback needing its own
# separate trigger for every chip click. Pure client-side array work — no
# need to round-trip to the server.
app.clientside_callback(
    """
    function(sortBy, visibleCount, chip, fullData) {
        if (!fullData || !fullData.length) {
            return window.dash_clientside.no_update;
        }
        var rows = fullData.filter(function(row) {
            var deltaPct = row["delta_shares_pct"];
            if (chip === "new") return deltaPct === null || deltaPct === undefined;
            if (chip === "added") return deltaPct !== null && deltaPct !== undefined && deltaPct > 0;
            if (chip === "trimmed") return deltaPct !== null && deltaPct !== undefined && deltaPct < 0;
            if (chip === "big") {
                var pw = row["portfolio_pct"];
                return pw !== null && pw !== undefined && pw > 1;
            }
            return true;  // "all"
        });
        if (sortBy && sortBy.length) {
            var columnId = sortBy[0].column_id;
            var desc = sortBy[0].direction === "desc";
            rows = rows.slice().sort(function(a, b) {
                var av = a[columnId], bv = b[columnId];
                var aNull = (av === null || av === undefined);
                var bNull = (bv === null || bv === undefined);
                if (aNull && bNull) return 0;
                if (aNull) return desc ? -1 : 1;
                if (bNull) return desc ? 1 : -1;
                if (av < bv) return desc ? 1 : -1;
                if (av > bv) return desc ? -1 : 1;
                return 0;
            });
        }
        return rows.slice(0, visibleCount);
    }
    """,
    Output("all-positions-table", "data", allow_duplicate=True),
    Input("all-positions-table", "sort_by"),
    Input("all-positions-visible-count", "data"),
    State("position-filter-chip", "data"),
    State("all-positions-full", "data"),
    prevent_initial_call=True,
)


def _politician_move_row_to_record(t):
    return {
        "ticker": t["ticker"],
        "transaction_type": t["transaction_type"],
        "transaction_date": t["transaction_date"],
        "amount_range": f"{_fmt_amount(t['amount_low'])} – {_fmt_amount(t['amount_high'])}",
    }


def _politician_position_row_to_record(p):
    return {
        "ticker": p["ticker"],
        "net_estimated_value": p["net_estimated_value"],
        "total_bought": p["total_bought"],
        "total_sold": p["total_sold"],
        "transaction_count": p["transaction_count"],
        "last_transaction_date": p["last_transaction_date"],
    }


def _president_summary_tiles(snapshot):
    filings = snapshot.get("filings") or []
    if not filings:
        return []
    latest = filings[0]
    filed = date.fromisoformat(latest["filed"])
    period = None
    if snapshot.get("first_trade") and snapshot.get("last_trade"):
        first, last = (f"{date.fromisoformat(snapshot[k]):%b %Y}" for k in ("first_trade", "last_trade"))
        period = first if first == last else f"{first} – {last}"
    bought = sum(f["bought"] for f in filings)
    sold = sum(f["sold"] for f in filings)
    return [
        html.A(_kpi_tile("Latest Filing", f"{filed:%b} {filed.day}, {filed.year}", "View source PDF"),
               href=latest["url"], target="_blank", rel="noopener noreferrer",
               style={"textDecoration": "none", "color": "inherit"}),
        _kpi_tile("Trades in Latest Filing", f"{latest['trades']:,}", "Stocks & ETFs"),
        _kpi_tile("Est. Bought / Sold", f"{_fmt_amount(bought)} / {_fmt_amount(sold)}",
                  f"{len(filings)} filing{'s' if len(filings) != 1 else ''}"),
        _kpi_tile("Period Covered", period),
    ]


def _generate_president():
    snapshot = load_president_snapshot()
    if not snapshot.get("all_positions"):
        return ("Donald J. Trump: no data available right now.", [], [], [], [], [], _PRESIDENT_NOTE)
    increases = [_politician_move_row_to_record(t) for t in snapshot["top_increases"]]
    decreases = [_politician_move_row_to_record(t) for t in snapshot["top_decreases"]]
    positions = [_politician_position_row_to_record(p) for p in snapshot["all_positions"]]
    return ("Found: Donald J. Trump (President)", increases, decreases, positions, positions,
            _president_summary_tiles(snapshot), _PRESIDENT_NOTE)


@app.callback(
    Output("politician-status-msg", "children"),
    Output("politician-increases-table", "data"),
    Output("politician-decreases-table", "data"),
    Output("politician-positions-table", "data"),
    Output("politician-positions-full", "data"),
    Output("president-summary-tiles", "children"),
    Output("politician-note", "children"),
    Output("politician-route", "data"),
    Input("politician-input", "value"),
    # "politician-positions-table" has other callbacks (filter_politician_
    # positions, clear_politician_filters) writing to it with
    # allow_duplicate=True; Dash requires this callback -- the non-duplicate
    # owner of that output -- to opt in with "initial_duplicate" rather
    # than a plain initial call to keep firing order well-defined. This is
    # also what makes the default dropdown selection (Nancy Pelosi) load
    # automatically on first visiting the tab, same as the other two
    # trackers, instead of showing an empty screen until a click.
    prevent_initial_call="initial_duplicate",
)
def generate_politician(dropdown_value):
    return (*_politician_outputs(dropdown_value), _politician_route(dropdown_value))


def _politician_outputs(dropdown_value):
    if not dropdown_value:
        return "Select a member of Congress.", [], [], [], [], [], _POLITICIAN_NOTE
    if dropdown_value.startswith("president|"):
        return _generate_president()

    # dropdown_value is already "chamber|last|first" -- the same key
    # load_member_positions_snapshot's dict uses (see
    # congress_trades._member_positions_key) -- so no live fetch is
    # needed to look this member up.
    _, last, first = dropdown_value.split("|", 2)
    display = f"{first} {last}".strip()
    try:
        snapshot = load_member_positions_snapshot()
    except (OSError, json.JSONDecodeError):
        return f"{display}: no data available right now.", [], [], [], [], [], _POLITICIAN_NOTE

    result = snapshot.get(dropdown_value)
    if result is None:
        return (f"{display}: no parseable stock transactions found in the latest snapshot.",
                [], [], [], [], [], _POLITICIAN_NOTE)

    resolved = result["candidate"]
    chamber_label = "Senator" if resolved["chamber"] == "senate" else "Representative"
    status = (f"Found: {resolved['display']} ({resolved['state_dst']})" if resolved["state_dst"]
              else f"Found: {resolved['display']} ({chamber_label})")
    increases = [_politician_move_row_to_record(t) for t in result["top_increases"]]
    decreases = [_politician_move_row_to_record(t) for t in result["top_decreases"]]
    positions = [_politician_position_row_to_record(p) for p in result["all_positions"]]
    return status, increases, decreases, positions, positions, [], _POLITICIAN_NOTE


@app.callback(
    Output("politician-input", "options"),
    Output("politician-input", "value"),
    Output("pending-member-selection", "data", allow_duplicate=True),
    Input("politician-chamber-tabs", "value"),
    State("pending-member-selection", "data"),
    prevent_initial_call=True,
)
def update_politician_roster(chamber, pending_selection):
    try:
        options, default_value = _politician_dropdown_options(chamber)
    except (PoliticianDataError, requests.RequestException):
        # e.g. the Senate eFD disclaimer page is unreachable or its markup
        # changed -- an empty dropdown beats crashing the chamber-tab switch.
        options, default_value = [], None
    # A row click on one of the summary tables above sets this when it
    # also had to switch chambers first (see select_member_from_summary) --
    # use it instead of that chamber's default member, then clear it so it
    # doesn't linger and hijack a later, ordinary chamber-tab click.
    value = pending_selection if pending_selection else default_value
    return options, value, None


def _recent_trade_row_to_record(t):
    return {
        "member": t["member"],
        "chamber": _CHAMBER_LABELS.get(t["chamber"], t["chamber"]),
        "ticker": t["ticker"],
        "transaction_type": t["transaction_type"],
        "transaction_date": t["transaction_date"],
        "amount_low": t["amount_low"],
        "amount_high": t["amount_high"],
        # Not shown as columns -- carried along so a row click can resolve
        # exactly which dropdown entry this member is (see
        # select_member_from_summary below).
        "chamber_raw": t["chamber"],
        "first": t["first"],
        "last": t["last"],
    }


def _leaderboard_row_to_record(e):
    return {
        "member": e["member"],
        "chamber": _CHAMBER_LABELS.get(e["chamber"], e["chamber"]),
        "net_estimated_value": e["net_estimated_value"],
        "transaction_count": e["transaction_count"],
        "chamber_raw": e["chamber"],
        "first": e["first"],
        "last": e["last"],
    }


# Trade amounts are disclosed as a $1K-$5M-ish dollar RANGE (STOCK Act
# filings don't require exact figures) -- a log scale is what makes both a
# "$1,001-$15,000" and a "$1M-$5M" trade's bar readable on the same axis
# without the small ones vanishing to a sliver.
_RANGE_BAR_L0 = math.log10(1000)
_RANGE_BAR_L1 = math.log10(5_000_000)


def _range_bar_metrics(amount_low, amount_high):
    lo = max(1000, min(amount_low or 1000, 5_000_000))
    hi = max(1000, min(amount_high or lo, 5_000_000))
    left_pct = (math.log10(lo) - _RANGE_BAR_L0) / (_RANGE_BAR_L1 - _RANGE_BAR_L0) * 100
    width_pct = max(4.0, (math.log10(hi) - math.log10(lo)) / (_RANGE_BAR_L1 - _RANGE_BAR_L0) * 100)
    return left_pct, width_pct


def _fmt_amount(v):
    if v is None:
        return "—"
    if v >= 1e6:
        # "$1M"/"$5M", not "$1.0M" -- but keeps "$2.5M".
        return f"${v / 1e6:.1f}".removesuffix(".0") + "M"
    if v >= 1e3:
        return f"${v / 1e3:.0f}K"
    return f"${v:,.0f}"


# Shared by _build_trade_row/_build_leaderboard_row's member-name span --
# an underline reads as "this is a link" on its own, unlike the row's
# hover-only background (.pol-row:hover in custom.css), which a touch
# device never shows at all. Plain --text (not an accent color) per
# feedback -- keeps the row's usual look, just underlined.
_CLICKABLE_NAME_STYLE = {"fontWeight": "500", "color": "var(--text)", "textDecoration": "underline"}


# id carries the (chamber, last, first) selection payload directly, rather
# than indexing into a separate data Store -- select_member_from_summary
# below reads it straight off ctx.triggered_id. `idx` is purely a
# uniqueness discriminator (a member can have many rows in this list,
# e.g. several trades in the same window) -- without it, two of that
# member's rows share one id/React key, which both throws "two children
# with the same key" and lets React's reconciliation hand a row's DOM
# node to the wrong record on re-render (confirmed via stress testing).
def _build_trade_row(r, idx):
    is_buy = r["transaction_type"] == "Purchase"
    pill_color = "var(--up)" if is_buy else "var(--down)"
    left_pct, width_pct = _range_bar_metrics(r["amount_low"], r["amount_high"])
    return html.Div(
        id={"type": "trade-row", "chamber": r["chamber_raw"], "last": r["last"], "first": r["first"],
            "idx": idx},
        n_clicks=0,
        className="pol-row",
        style={"display": "grid",
               "gridTemplateColumns": "minmax(150px,1.6fr) 52px 48px minmax(100px,1.2fr) 52px",
               "gap": "12px", "alignItems": "center", "padding": "12px 0",
               "borderBottom": "1px solid var(--border)", "fontSize": "13px", "cursor": "pointer"},
        children=[
            html.Div(
                style={"display": "flex", "flexDirection": "column", "gap": "2px", "minWidth": "0"},
                children=[
                    # Underlined + accent-colored (not just a hover
                    # background on the whole row, see .pol-row:hover in
                    # custom.css) so it reads as a link on its own --
                    # relying only on hover wasn't discoverable on touch,
                    # where there's no hover state at all.
                    html.Span(r["member"], style=_CLICKABLE_NAME_STYLE),
                    html.Span(r["chamber"], style={"fontSize": "12px", "color": "var(--body-text)"}),
                ],
            ),
            html.Span(r["ticker"], style={"fontFamily": "'IBM Plex Mono', monospace", "fontWeight": "500",
                                            "color": "var(--security-text)"}),
            html.Span(
                "BUY" if is_buy else "SELL",
                style={"fontSize": "11px", "fontWeight": "600", "letterSpacing": "0.04em",
                       "textAlign": "center", "padding": "3px 0", "borderRadius": "4px",
                       "backgroundColor": "rgba(76,195,138,0.14)" if is_buy else "rgba(229,103,90,0.14)",
                       "color": pill_color},
            ),
            html.Div(
                style={"display": "flex", "flexDirection": "column", "gap": "4px"},
                children=[
                    html.Div(
                        style={"position": "relative", "height": "4px", "backgroundColor": "var(--card-bg-2)",
                               "borderRadius": "2px"},
                        children=html.Div(style={"position": "absolute", "top": "0", "height": "4px",
                                                   "borderRadius": "2px", "backgroundColor": pill_color,
                                                   "left": f"{left_pct}%", "width": f"{width_pct}%"}),
                    ),
                    html.Span(f"{_fmt_amount(r['amount_low'])} – {_fmt_amount(r['amount_high'])}",
                               style={"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "11px",
                                      "color": "var(--body-text)"}),
                ],
            ),
            html.Span(r["transaction_date"], style={"fontFamily": "'IBM Plex Mono', monospace",
                                                       "fontSize": "12px", "color": "var(--body-text)",
                                                       "textAlign": "right"}),
        ],
    )


def _build_leaderboard_row(r, rank):
    return html.Div(
        id={"type": "leaderboard-row", "chamber": r["chamber_raw"], "last": r["last"], "first": r["first"]},
        n_clicks=0,
        className="pol-row",
        style={"display": "grid", "gridTemplateColumns": "22px minmax(0,1fr) auto", "gap": "10px",
               "alignItems": "center", "padding": "11px 0", "borderBottom": "1px solid var(--border)",
               "fontSize": "13px", "cursor": "pointer"},
        children=[
            html.Span(str(rank), style={"fontFamily": "'IBM Plex Mono', monospace", "fontSize": "12px",
                                          "color": "var(--body-text)"}),
            html.Div(
                style={"display": "flex", "flexDirection": "column", "gap": "2px", "minWidth": "0"},
                children=[
                    html.Span(r["member"], style=_CLICKABLE_NAME_STYLE),
                    html.Span(r["chamber"], style={"fontSize": "12px", "color": "var(--body-text)"}),
                ],
            ),
            html.Span(_fmt_amount(r["net_estimated_value"]),
                      style={"fontFamily": "'IBM Plex Mono', monospace", "color": "var(--text)"}),
        ],
    )


@app.callback(
    Output("recent-trades-records", "data"),
    Output("congress-leaderboard-records", "data"),
    Output("recent-trades-visible-count", "data"),
    Output("congress-leaderboard-visible-count", "data"),
    Input("politician-panel", "children"),
    prevent_initial_call=True,
)
def load_activity_summary(_panel_children):
    # Fires as soon as the Politicians panel itself exists (build_politician_panel
    # above) rather than on a fixed delay -- there used to be an 800ms
    # dcc.Interval here, there to let the page settle before this kicked
    # off its own fetch during the old eager page-load. That rationale's
    # gone now that this panel only gets built on first visit in the
    # first place; a fixed delay on top of that would just be pure added
    # latency. Reads the repo-committed snapshot rather than scraping/
    # parsing PTR filings live -- that live build was OOM-killing the
    # production instance even serialized to one at a time. See
    # congress_trades.load_activity_summary_snapshot and
    # build_congress_snapshot.py for how the snapshot gets refreshed.
    #
    # Only stores the raw record lists here -- building all ~230 of them
    # into actual row components (render_trade_rows/render_leaderboard_rows
    # below) in one shot was itself the real cost (~20s of Dash-renderer
    # work confirmed via CPU profiling, not the data load), so that's
    # deferred to a growing prefix instead. See the scroll-poll clientside
    # callbacks below for how that prefix grows.
    try:
        summary = load_activity_summary_snapshot()
    except (OSError, json.JSONDecodeError):
        return [], [], _ACTIVITY_PAGE_SIZE, _ACTIVITY_PAGE_SIZE
    recent = [_recent_trade_row_to_record(t) for t in summary["recent_trades"][:150]]
    leaderboard = [_leaderboard_row_to_record(e) for e in summary["leaderboard"][:100]]
    return recent, leaderboard, _ACTIVITY_PAGE_SIZE, _ACTIVITY_PAGE_SIZE


@app.callback(
    Output("recent-trades-container", "children"),
    Input("recent-trades-visible-count", "data"),
    State("recent-trades-records", "data"),
    prevent_initial_call=True,
)
def render_trade_rows(visible_count, records):
    return [_build_trade_row(r, i) for i, r in enumerate((records or [])[:visible_count])]


@app.callback(
    Output("congress-leaderboard-container", "children"),
    Input("congress-leaderboard-visible-count", "data"),
    State("congress-leaderboard-records", "data"),
    prevent_initial_call=True,
)
def render_leaderboard_rows(visible_count, records):
    # Rank stays correct as visible_count grows since the slice always
    # starts at 0 -- enumerate's index is always the true rank.
    return [_build_leaderboard_row(r, i + 1) for i, r in enumerate((records or [])[:visible_count])]


# Infinite scroll for Recent Trades/Leaderboard -- same poll-not-listener
# reasoning as the All Equity Positions table's scroll-poll-interval
# (search that id above): a listener attached directly to these cards'
# contents would go stale once render_trade_rows/render_leaderboard_rows
# replace them. Simpler selector than that table's version needs, though
# -- the scrollable element here is just this card's own plain
# overflowY:auto div (_politician_tracker_children above), not a
# DataTable's internal, unpredictably-classed wrapper.
app.clientside_callback(
    """
    function(_n_intervals, visibleCount, records) {
        if (!records || !records.length || visibleCount >= records.length) {
            return window.dash_clientside.no_update;
        }
        var container = document.getElementById("recent-trades-container");
        if (!container) return window.dash_clientside.no_update;
        var scroller = container.parentElement;
        // A hidden ancestor (switched away to another tab) collapses
        // scrollTop/clientHeight/scrollHeight all to 0, which satisfies
        // the nearBottom inequality trivially (0 >= -80) -- without this
        // guard the poll silently grows to the full row count every time
        // the tab is hidden, defeating the whole point of windowed
        // rendering for whoever switches away and back (confirmed via
        // CPU/row-count investigation: 30 -> 150 rows in ~7.5s unseen).
        if (scroller.clientHeight === 0) return window.dash_clientside.no_update;
        var nearBottom = (scroller.scrollTop + scroller.clientHeight) >= (scroller.scrollHeight - 80);
        if (nearBottom) return Math.min(visibleCount + %(page_size)d, records.length);
        return window.dash_clientside.no_update;
    }
    """ % {"page_size": _ACTIVITY_PAGE_SIZE},
    Output("recent-trades-visible-count", "data", allow_duplicate=True),
    Input("recent-trades-scroll-poll", "n_intervals"),
    State("recent-trades-visible-count", "data"),
    State("recent-trades-records", "data"),
    prevent_initial_call=True,
)
app.clientside_callback(
    """
    function(_n_intervals, visibleCount, records) {
        if (!records || !records.length || visibleCount >= records.length) {
            return window.dash_clientside.no_update;
        }
        var container = document.getElementById("congress-leaderboard-container");
        if (!container) return window.dash_clientside.no_update;
        var scroller = container.parentElement;
        // See the matching guard in the recent-trades-scroll-poll callback
        // above -- same hidden-tab false positive.
        if (scroller.clientHeight === 0) return window.dash_clientside.no_update;
        var nearBottom = (scroller.scrollTop + scroller.clientHeight) >= (scroller.scrollHeight - 80);
        if (nearBottom) return Math.min(visibleCount + %(page_size)d, records.length);
        return window.dash_clientside.no_update;
    }
    """ % {"page_size": _ACTIVITY_PAGE_SIZE},
    Output("congress-leaderboard-visible-count", "data", allow_duplicate=True),
    Input("congress-leaderboard-scroll-poll", "n_intervals"),
    State("congress-leaderboard-visible-count", "data"),
    State("congress-leaderboard-records", "data"),
    prevent_initial_call=True,
)


@app.callback(
    Output("pending-member-selection", "data", allow_duplicate=True),
    Output("scroll-to-lookup-trigger", "data", allow_duplicate=True),
    Input({"type": "trade-row", "chamber": ALL, "last": ALL, "first": ALL, "idx": ALL}, "n_clicks"),
    Input({"type": "leaderboard-row", "chamber": ALL, "last": ALL, "first": ALL}, "n_clicks"),
    prevent_initial_call=True,
)
def select_member_from_summary(trade_clicks, leaderboard_clicks):
    # Routes through pending-member-selection unconditionally -- same vs.
    # cross chamber is entirely apply_pending_politician_selection's call
    # now (it reads politician-chamber-tabs' current value itself, safely,
    # since it only acts once the Politicians panel exists). This
    # callback previously wrote directly to politician-chamber-tabs/
    # politician-input for the same-chamber case, which was a latent bug
    # predating today's fixes: trade-row/leaderboard-row (this callback's
    # own Inputs) live entirely inside the lazily-built Politicians
    # panel, so the same-chamber branch's direct writes -- reached
    # whenever this fired at all, including the harmless all-zero-clicks
    # case the guard below exists for -- would target not-yet-existing
    # components before the panel's first visit, silently discarding
    # this callback's entire response (same failure mode documented on
    # select_global_search_result above).
    if not any(trade_clicks or []) and not any(leaderboard_clicks or []):
        raise PreventUpdate  # fires with all-zero clicks whenever either row list re-renders
    target = ctx.triggered_id
    chamber = target["chamber"]
    return f"{chamber}|{target['last']}|{target['first']}", "politician"


# Politician position counts are small enough (tens of tickers, not
# thousands like a large 13F filer) that there's no need for the manager
# tracker's incremental-load/virtualization machinery — just filter the
# already-fully-loaded set server-side and let the table's native sort
# handle column sorting. Filters only take effect on "Calculate" -- filter
# fields are State here, not Input. "Clear Filters" is handled entirely by
# clear_politician_filters below rather than also being an Input here:
# that callback and this one would be two independent requests fired from
# the same click with no ordering guarantee between them, and this one
# reads the filter fields' values as State -- if it happened to run before
# the other callback's cleared values reached the browser, it would filter
# by the stale (pre-clear) values instead of showing everything.
@app.callback(
    Output("politician-positions-table", "data", allow_duplicate=True),
    Input("calculate-politician-filters-btn", "n_clicks"),
    *[State(f"pol-filter-{field}-min", "value") for field in _POLITICIAN_FILTER_FIELDS],
    *[State(f"pol-filter-{field}-max", "value") for field in _POLITICIAN_FILTER_FIELDS],
    State("politician-positions-full", "data"),
    prevent_initial_call=True,
)
def filter_politician_positions(_calculate_clicks, *args):
    n = len(_POLITICIAN_FILTER_FIELDS)
    mins = args[:n]
    maxs = args[n:2 * n]
    full_data = args[2 * n]
    if not full_data:
        return no_update
    rows = []
    for row in full_data:
        keep = True
        for field, lo, hi in zip(_POLITICIAN_FILTER_FIELDS, mins, maxs):
            v = row.get(field)
            if lo is not None and not (v >= lo):
                keep = False
                break
            if hi is not None and not (v <= hi):
                keep = False
                break
        if keep:
            rows.append(row)
    return rows


@app.callback(
    [Output(f"pol-filter-{field}-min", "value") for field in _POLITICIAN_FILTER_FIELDS]
    + [Output(f"pol-filter-{field}-max", "value") for field in _POLITICIAN_FILTER_FIELDS]
    + [Output("politician-positions-table", "data", allow_duplicate=True)],
    Input("clear-politician-filters-btn", "n_clicks"),
    State("politician-positions-full", "data"),
    prevent_initial_call=True,
)
def clear_politician_filters(_n_clicks, full_data):
    # sort_action="native" on this table means it re-applies whatever
    # column sort is active to new data on its own -- no need to
    # replicate that here the way clear_position_filters (manager tracker,
    # which uses sort_action="custom") has to.
    return [None] * (len(_POLITICIAN_FILTER_FIELDS) * 2) + [full_data or []]


# ---------------------------------------------------------------------------
# Portfolio callbacks (see the Portfolios notes above _MONO)
# ---------------------------------------------------------------------------

_PF_NOTE_STYLE = {"padding": "10px 20px", "display": "flex", "justifyContent": "space-between",
                  "alignItems": "center", "gap": "12px", "fontSize": "13px", "color": "var(--accent)",
                  "backgroundColor": "var(--pill-active)", "borderBottom": _PF_ROW_LINE}
_PF_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")
# Two numbers within this are the same edit: inputs show values rounded to
# cents / hundredths of a percent, and re-rendering them echoes that rounded
# value back -- which must not overwrite the stored, unrounded one.
_PF_SAME_VALUE = 0.0051

# Every view switch sets the same 11 props: which view is active, each
# panel's visibility, and the three tracker nav rows' active styling.
_VIEW_SWITCH_OUTPUTS = [
    Output("active-view", "data", allow_duplicate=True),
    Output("company-panel", "style", allow_duplicate=True),
    Output("manager-panel", "style", allow_duplicate=True),
    Output("politician-panel", "style", allow_duplicate=True),
    Output("portfolio-panel", "style", allow_duplicate=True),
    Output("nav-managers", "style", allow_duplicate=True),
    Output("nav-managers-dot", "style", allow_duplicate=True),
    Output("nav-congress", "style", allow_duplicate=True),
    Output("nav-congress-dot", "style", allow_duplicate=True),
    Output("nav-companies", "style", allow_duplicate=True),
    Output("nav-companies-dot", "style", allow_duplicate=True),
]


def _view_switch_values(view):
    shown = lambda v: {"display": "block" if view == v else "none"}  # noqa: E731
    return (view, shown("company"), shown("manager"), shown("politician"), shown("portfolio"),
            _sidebar_nav_row_style(view == "manager"), _sidebar_nav_dot_style(view == "manager"),
            _sidebar_nav_row_style(view == "politician"), _sidebar_nav_dot_style(view == "politician"),
            _sidebar_nav_row_style(view == "company"), _sidebar_nav_dot_style(view == "company"))


# ---------------------------------------------------------------------------
# URL routing -- see assets/routes.js
# ---------------------------------------------------------------------------
# URL -> app, on page load and back/forward. One callback for both, and one
# that writes every store the rest of the app reacts to itself: on page load,
# a clientside callback chained off another's output doesn't fire reliably.
app.clientside_callback(
    """
    function(_load, pop) {
        const nu = window.dash_clientside.no_update;
        const routes = window.stockpickRoutes;
        const isPop = !!pop;  // null until the first back/forward
        const route = isPop ? pop : routes.initial();
        const viewValues = %(views)s;
        const nViewOutputs = viewValues["manager"].length;
        const switching = route.view !== routes.currentView();
        if (isPop && switching) requestAnimationFrame(function () { window.scrollTo(0, 0); });
        return [
            // Back/forward to a company is handled by pending-company-selection.
            !isPop || (route.load && route.view !== "company") ? route : nu,
            ...(switching ? viewValues[route.view] : Array(nViewOutputs).fill(nu)),
            route.load && route.view === "company" ? (route.id || %(ticker)s) : nu,
            route.load && route.id ? route.view : nu,
        ];
    }
    """ % {"views": json.dumps({v: _view_switch_values(v) for v in ("manager", "company", "politician", "portfolio")}),
           "ticker": json.dumps(_DEFAULT_TICKER)},
    Output("route", "data"),
    *_VIEW_SWITCH_OUTPUTS,
    Output("pending-company-selection", "data", allow_duplicate=True),
    Output("scroll-to-lookup-trigger", "data", allow_duplicate=True),
    Input("page-load-trigger", "data"),
    Input("route-pop", "data"),
    prevent_initial_call="initial_duplicate",
)


@app.callback(
    Output("pending-member-selection", "data", allow_duplicate=True),
    Input("route", "data"),
    prevent_initial_call=True,
)
def open_route_politician(route):
    key = _route_politician_key(route)
    if not key:
        raise PreventUpdate
    return key


# App -> URL: report what's open to routes.js. Separate callbacks because
# ticker-store and politician-route only exist once their panel is built.
app.clientside_callback(
    """function(view) { window.stockpickRoutes.set("view", view || "manager"); }""",
    Input("active-view", "data"),
)
app.clientside_callback(
    """
    function(meta) {
        if (!meta) return;
        window.stockpickRoutes.set("manager",
            {id: meta.slug || String(meta.cik), isDefault: meta.is_default, label: meta.name});
    }
    """,
    Input("manager-positions-meta", "data"),
)
app.clientside_callback(
    """
    function(route) {
        if (!route) return;
        window.stockpickRoutes.set("politician",
            {id: route.slug, isDefault: route.is_default, label: route.name});
    }
    """,
    Input("politician-route", "data"),
)
_REPORT_TICKER_JS = """
    function(value) {
        const ticker = value && value.ticker ? value.ticker : value;
        if (!ticker) return;
        window.stockpickRoutes.set("company", {id: ticker, isDefault: ticker === %s, label: ticker});
    }
""" % json.dumps(_DEFAULT_TICKER)
# The pick itself, so the URL changes right away...
app.clientside_callback(_REPORT_TICKER_JS, Input("pending-company-selection", "data"))
# ...and what actually loaded, which also covers the Companies view's own search.
app.clientside_callback(_REPORT_TICKER_JS, Input("ticker-store", "data"))


def _pf_panel_open(style):
    return (style or {}).get("display") == "block"


def _portfolios_base(local):
    """Same idea as _watchlist_base: the account's saved portfolios when
    logged in (another device may have changed them), else this browser's."""
    if accounts.current_user.is_authenticated:
        return accounts.load_portfolios(accounts.current_user.id)
    return accounts.clean_portfolios(local)


def _commit_portfolios(portfolios):
    if accounts.current_user.is_authenticated:
        return accounts.save_portfolios(accounts.current_user.id, portfolios)
    return accounts.clean_portfolios(portfolios)


def _pf_resolve_ticker(text):
    """A typed ticker or company name -> (TICKER, quote), or (None, reason)."""
    q = (text or "").strip()
    if not q:
        return None, None
    companies = load_ticker_map(_session)
    candidates = []
    if _PF_TICKER_RE.match(q.upper()):
        candidates.append(q.upper())
    candidates += [c["ticker"].upper() for c in search_companies(q, companies, limit=1)]
    for t in dict.fromkeys(candidates):
        quote = fetch_quotes([t]).get(t)
        if quote and quote.get("price"):
            return t, quote
    return None, (f"No price data for {q.upper()}" if candidates else f"No match for “{q}”")


@app.callback(
    Output("sidebar-portfolios-list", "children"),
    Input("portfolios-store", "data"),
    Input("active-portfolio", "data"),
    Input("portfolio-panel", "style"),
)
def render_portfolio_nav(portfolios, active_id, panel_style):
    return _render_portfolio_nav(accounts.clean_portfolios(portfolios), active_id, _pf_panel_open(panel_style))


# Each sidebar portfolio's day change, filled in after the rows render (same
# pattern as update_watchlist_metrics, and on the same 5-minute refresh).
@app.callback(
    Output({"type": "pf-nav-metric", "id": ALL}, "children"),
    Input("sidebar-portfolios-list", "children"),
    Input("watchlist-refresh", "n_intervals"),
    State("portfolios-store", "data"),
)
def update_portfolio_nav_metrics(_rows, _n, portfolios):
    ids = [o["id"]["id"] for o in ctx.outputs_list]
    if not ids:
        return []
    by_id = {p["id"]: p for p in accounts.clean_portfolios(portfolios)}
    tickers = {h["t"] for p in by_id.values() for h in p["holdings"]}
    quotes = fetch_quotes(tickers) if tickers else {}
    return [_pf_nav_metric(by_id[i], quotes) if i in by_id else "" for i in ids]


# A sidebar portfolio click: switch to the Portfolio view and show that
# portfolio. Clientside for the same instant feel as the tracker nav.
app.clientside_callback(
    """
    function(clicks) {
        const nu = window.dash_clientside.no_update;
        const cc = window.dash_clientside.callback_context;
        // Fires with all-zero clicks whenever the list re-renders.
        const hit = (cc.triggered || []).find(function (t) { return t.value; });
        if (!hit) { return Array(12).fill(nu); }
        const id = JSON.parse(hit.prop_id.slice(0, hit.prop_id.lastIndexOf("."))).id;
        const panel = document.getElementById("portfolio-panel");
        if (!panel || panel.style.display === "none") {
            requestAnimationFrame(function () { window.scrollTo(0, 0); });
        }
        const hide = {display: "none"};
        const row = {display: "flex", alignItems: "center", gap: "10px", padding: "9px 10px",
                     borderRadius: "7px", cursor: "pointer", fontSize: "14px", fontWeight: "500",
                     backgroundColor: "transparent", color: "var(--body-text)"};
        const dot = {width: "6px", height: "6px", borderRadius: "50%", flex: "0 0 auto",
                     backgroundColor: "var(--border)"};
        return ["portfolio", hide, hide, hide, {display: "block"}, row, dot, row, dot, row, dot, id];
    }
    """,
    *_VIEW_SWITCH_OUTPUTS,
    Output("active-portfolio", "data", allow_duplicate=True),
    Input({"type": "pf-nav", "id": ALL}, "n_clicks"),
    prevent_initial_call=True,
)


@app.callback(
    Output("portfolios-store", "data", allow_duplicate=True),
    Output("active-portfolio", "data", allow_duplicate=True),
    *_VIEW_SWITCH_OUTPUTS,
    # The sidebar's "+", the Portfolio view header's "+ New portfolio", and
    # the empty state's "Create a portfolio".
    Input("pf-new-btn", "n_clicks"),
    Input("pf-new-header-btn", "n_clicks"),
    Input("pf-new-empty-btn", "n_clicks"),
    State("portfolios-store", "data"),
    prevent_initial_call=True,
)
def new_portfolio(_sidebar_clicks, _header_clicks, _empty_clicks, local):
    if not ctx.triggered or not ctx.triggered[0]["value"]:
        raise PreventUpdate
    portfolios = _portfolios_base(local)
    if len(portfolios) >= _PF_MAX_PORTFOLIOS:
        raise PreventUpdate
    p = _pf_new_portfolio(portfolios)
    portfolios.append(p)
    return (_commit_portfolios(portfolios), p["id"], *_view_switch_values("portfolio"))


# --- Companies tab: "+ Add to list" -------------------------------------------
# One pill next to the ticker search (see add-to-wrap) whose menu saves the
# stock on screen to the sidebar watchlist (a toggle) or to any portfolio.
# Adding to an existing portfolio keeps you on the stock, the menu open, so
# several lists can be ticked in a row; a portfolio that already holds it
# opens instead (removing a sized position from a menu would be too easy to
# do by accident -- that's the holdings table's ×). "New portfolio" creates
# one holding the stock and opens it to be sized and renamed.

def _add_to_ticker(ticker_store):
    t = str((ticker_store or {}).get("ticker") or "").strip().upper()
    return t if _PF_TICKER_RE.match(t) else None


def _add_to_lists(ticker, watch_items, portfolios):
    """(is `ticker` on the sidebar watchlist, [portfolios holding it])."""
    if not ticker:
        return False, []
    return (ticker in _sidebar_watch_tickers(watch_items),
            [p for p in portfolios if any(h["t"] == ticker for h in p["holdings"])])


def _add_to_button_children(saved_on):
    """The pill: "+ Add to list ▾", or a check and where the stock is saved."""
    caret = html.Span("▾", className="add-to-caret", **{"aria-hidden": "true"})
    if not saved_on:
        return [html.Span("+", className="add-to-icon", **{"aria-hidden": "true"}), html.Span("Add to list"), caret]
    label = _pf_short_name(saved_on[0], 22) if len(saved_on) == 1 else f"In {len(saved_on)} lists"
    return [html.Span("✓", className="add-to-icon", **{"aria-hidden": "true"}), html.Span(label), caret]


def _add_to_item(kind, pid, label, checked, aside=None, navigates=False, title=None):
    # data-closes-menu: custom.js closes the menu on these clicks, since
    # they switch to the Portfolio view.
    extra = {"data-closes-menu": "1"} if navigates else {}
    if kind == "new":
        mark, extra["role"] = "+", "menuitem"
    else:
        mark = "✓" if checked else ""
        extra.update({"role": "menuitemcheckbox", "aria-checked": "true" if checked else "false"})
    btn = html.Button(
        id={"type": "add-to-item", "kind": kind, "pid": pid}, n_clicks=0, type="button", className="add-to-item",
        children=[html.Span(mark, className="add-to-check", **{"aria-hidden": "true"}),
                  html.Span(label, className="add-to-label")]
                 + ([html.Span(aside, className="add-to-aside")] if aside else []),
        **extra)
    if title:
        btn.title = title
    return btn


def _render_add_to_menu_items(ticker, watch_items, portfolios):
    if not ticker:
        return html.Div("Look up a stock to save it to a list.", className="add-to-empty")
    on_watch, holding = _add_to_lists(ticker, watch_items, portfolios)
    held_ids = {p["id"] for p in holding}
    items = [_add_to_item("watchlist", "", "Watchlist", on_watch, aside="sidebar",
                          title=f"Remove {ticker} from your watchlist" if on_watch
                          else f"Add {ticker} to your watchlist"),
             html.Div("Portfolios", className="add-to-section")]
    for p in portfolios:
        if p["id"] in held_ids:
            h = next(h for h in p["holdings"] if h["t"] == ticker)
            items.append(_add_to_item("portfolio", p["id"], p["name"], True,
                                      aside="Open →" if h["tx"] else "Record buy →", navigates=True,
                                      title=f"{ticker} is in {p['name']} — open it"))
        else:
            items.append(_add_to_item("portfolio", p["id"], p["name"], False, title=f"Add {ticker} to {p['name']}"))
    if len(portfolios) < _PF_MAX_PORTFOLIOS:
        items.append(_add_to_item("new", "", "New portfolio" if portfolios else "Create a portfolio", False,
                                  navigates=True, title=f"Start a new portfolio with {ticker} in it"))
    return items


@app.callback(
    Output("add-to-btn", "children"),
    Output("add-to-btn", "className"),
    Output("add-to-menu", "children"),
    Input("ticker-store", "data"),
    Input("watchlist-store", "data"),
    Input("portfolios-store", "data"),
)
def render_add_to_menu(ticker_store, watch_items, portfolios):
    ticker = _add_to_ticker(ticker_store)
    portfolios = accounts.clean_portfolios(portfolios)
    on_watch, holding = _add_to_lists(ticker, watch_items, portfolios)
    saved_on = (["Watchlist"] if on_watch else []) + [p["name"] for p in holding]
    return (_add_to_button_children(saved_on), "add-to-btn saved" if saved_on else "add-to-btn",
            _render_add_to_menu_items(ticker, watch_items, portfolios))


_NO_VIEW_SWITCH = (no_update,) * len(_VIEW_SWITCH_OUTPUTS)


@app.callback(
    Output("watchlist-store", "data", allow_duplicate=True),
    Output("portfolios-store", "data", allow_duplicate=True),
    Output("active-portfolio", "data", allow_duplicate=True),
    *_VIEW_SWITCH_OUTPUTS,
    Output("pf-note-text", "children", allow_duplicate=True),
    Output("pf-note", "style", allow_duplicate=True),
    Output("pf-note-owner", "data", allow_duplicate=True),
    Input({"type": "add-to-item", "kind": ALL, "pid": ALL}, "n_clicks"),
    State("ticker-store", "data"),
    State("watchlist-store", "data"),
    State("portfolios-store", "data"),
    prevent_initial_call=True,
)
def add_to_list(_clicks, ticker_store, local_watch, local_portfolios):
    if not ctx.triggered or not ctx.triggered[0]["value"]:
        raise PreventUpdate  # fires with all-zero clicks whenever the menu re-renders
    ticker = _add_to_ticker(ticker_store)
    if not ticker:
        raise PreventUpdate
    kind, pid = ctx.triggered_id["kind"], ctx.triggered_id["pid"]

    if kind == "watchlist":
        items = _watchlist_base(local_watch)
        kept = [i for i in items
                if not (i.get("kind") == "company" and str(i.get("key") or "").strip().upper() == ticker)]
        if len(kept) == len(items):
            kept.append({"kind": "company", "key": ticker_store["ticker"],
                         "label": ticker_store.get("title") or ticker})
        return (_commit_watchlist(kept), no_update, no_update, *_NO_VIEW_SWITCH, no_update, no_update, no_update)

    portfolios = _portfolios_base(local_portfolios)
    if kind == "new":
        if len(portfolios) >= _PF_MAX_PORTFOLIOS:
            raise PreventUpdate
        p = _pf_new_portfolio(portfolios)
        portfolios.append(p)
    else:
        p = next((x for x in portfolios if x["id"] == pid), None)
        if p is None:
            raise PreventUpdate
        held = next((h for h in p["holdings"] if h["t"] == ticker), None)
        if held is not None:
            # Already held: open it -- with the sizing nudge if no buy is recorded.
            if held["tx"]:
                return (no_update, no_update, p["id"], *_view_switch_values("portfolio"), no_update, no_update,
                        no_update)
            return (no_update, no_update, p["id"], *_view_switch_values("portfolio"), _pf_sized_note(p, ticker),
                    _PF_NOTE_STYLE, p["id"])

    _pf_add_holding(p, ticker)
    store = _commit_portfolios(portfolios)
    if kind != "new":
        return (no_update, store, no_update, *_NO_VIEW_SWITCH, no_update, no_update, no_update)
    note = _pf_sized_note(p, ticker) + " Click Rename to name the portfolio."
    return (no_update, store, p["id"], *_view_switch_values("portfolio"), note, _PF_NOTE_STYLE, p["id"])


def _pf_number(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else None


def _pf_oversold_message(t, holding):
    """Why `holding`'s transactions don't add up (a sale of more shares
    than were held on its date), or None if they do."""
    if not any(tx["k"] == "s" for tx in holding["tx"]):
        return None
    days = [d for tx in holding["tx"] for d in (portfolio_data.parse_day(tx["d"]),
                                                 portfolio_data.parse_day(tx["sd"])) if d]
    hist = portfolio_data.history(t, min(days)) if days else None
    bad = portfolio_data.oversold(holding, hist)
    if bad is None:
        return None
    lot, held = bad
    when = f"on {_pf_day(lot['d'])}" if lot["d"] else "then"
    return (f"You held {_pf_shares(held)} share{'s' if held != 1 else ''} of {t} {when} — "
            f"a sale can't be more than that.")


def _pf_save_trade(p, trade):
    """Applies the trade dialog's entry to `p`. Returns an error message to
    show in the dialog, or None when saved."""
    tctx = trade["ctx"] or {}
    t = str(tctx.get("t") or "")
    if not _PF_TICKER_RE.match(t):
        return "Pick a stock first."
    day = portfolio_data.parse_day(trade["date"])
    price, qty = _pf_number(trade["price"]), _pf_number(trade["qty"])
    if day is None or day > date.today():
        return "Pick the date of the trade."
    if not price or price <= 0:
        return "Enter the price per share."
    if not qty or qty <= 0:
        return "Enter how many shares." if trade["unit"] == "sh" else "Enter the dollar amount."
    shares = qty if trade["unit"] == "sh" else qty / price
    kind = "s" if trade["kind"] == "s" else "b"
    edit_id = tctx.get("edit")
    h = next((x for x in p["holdings"] if x["t"] == t), None)
    is_new = h is None
    if is_new:
        if kind == "s":
            return f"You don't hold any {t} to sell."
        if len(p["holdings"]) >= 100:
            return "This portfolio is full (100 holdings)."
        h = {"t": t, "target": 0.0, "tx": []}
    tx = {"id": edit_id or secrets.token_hex(4), "k": kind, "d": day.isoformat(), "sh": shares, "px": price,
          "sd": date.today().isoformat()}
    if edit_id:
        if not any(x["id"] == edit_id for x in h["tx"]):
            return "That transaction is gone — close this and try again."
        candidate = [tx if x["id"] == edit_id else x for x in h["tx"]]
    else:
        if len(h["tx"]) >= 250:
            return f"{t} has the most transactions a holding can keep (250)."
        candidate = h["tx"] + [tx]
    err = _pf_oversold_message(t, {**h, "tx": candidate})
    if err:
        return err
    h["tx"] = candidate
    if is_new:
        p["holdings"].append(h)
        p["watch"] = [w for w in p["watch"] if w != t]
    if not edit_id:
        use_cash = "on" in (trade["cash"] or [])
        p["uc"] = use_cash
        if use_cash:
            amount = shares * price
            p["cash"] = round(max(0.0, p["cash"] - amount) if kind == "b" else p["cash"] + amount, 2)
    return None


# Every edit to the open portfolio. One callback (rather than one per
# control) so there's a single writer of portfolios-store per change.
# Re-rendering the holdings/watchlist rows re-fires the pattern-matched
# Inputs with their current values, so each change is applied only if it
# actually differs from what's stored (or is a real click).
@app.callback(
    Output("portfolios-store", "data", allow_duplicate=True),
    Output("active-portfolio", "data", allow_duplicate=True),
    Output("pf-watch-input", "value"),
    Output("pf-watch-msg", "children"),
    Output("pf-note-text", "children"),
    Output("pf-note", "style", allow_duplicate=True),
    Output("watchlist-store", "data", allow_duplicate=True),
    Output("pf-tx-modal", "style", allow_duplicate=True),
    Output("pf-tx-msg", "children", allow_duplicate=True),
    Input("pf-name-input", "value"),
    Input("pf-cash-input", "value"),
    Input({"type": "pf-target", "t": ALL}, "value"),
    Input("pf-tx-save", "n_clicks"),
    Input({"type": "pf-tx-del", "t": ALL, "id": ALL, "v": ALL}, "submit_n_clicks"),
    Input({"type": "pf-remove", "t": ALL, "v": ALL}, "submit_n_clicks"),
    Input({"type": "pf-remove-empty", "t": ALL}, "n_clicks"),
    Input("pf-watch-input", "n_submit"),
    Input({"type": "pf-watch-suggest", "t": ALL}, "n_clicks"),
    Input({"type": "pf-watch-remove", "t": ALL}, "n_clicks"),
    Input("pf-delete-confirm", "submit_n_clicks"),
    State("portfolios-store", "data"),
    State("active-portfolio", "data"),
    State("pf-watch-input", "value"),
    State("watchlist-store", "data"),
    State("pf-tx-ctx", "data"),
    State("pf-tx-kind", "data"),
    State("pf-tx-unit", "data"),
    State("pf-tx-date", "date"),
    State("pf-tx-price", "value"),
    State("pf-tx-qty", "value"),
    State("pf-tx-cash", "value"),
    prevent_initial_call=True,
)
def edit_portfolio(*args):
    (local, active_id, watch_text, local_watchlist,
     tx_ctx, tx_kind, tx_unit, tx_date, tx_price, tx_qty, tx_cash) = args[-11:]
    portfolios = _portfolios_base(local)
    p = _pf_find(portfolios, active_id)
    if p is None:
        raise PreventUpdate
    sidebar_items = _watchlist_base(local_watchlist)
    values = {t["prop_id"]: t["value"] for t in ctx.triggered}
    changed = False
    out = {"active": no_update, "watch_value": no_update, "watch_msg": no_update, "note": no_update,
           "watchlist": no_update, "modal": no_update, "tx_msg": no_update}
    watch_all = lambda: _pf_watch_tickers(p, sidebar_items)  # noqa: E731
    held = lambda: {h["t"] for h in p["holdings"]}  # noqa: E731

    def holding(t):
        return next((h for h in p["holdings"] if h["t"] == t), None)

    for prop_id, cid in ctx.triggered_prop_ids.items():
        value = values.get(prop_id)
        kind = cid["type"] if isinstance(cid, dict) else cid
        t = cid.get("t") if isinstance(cid, dict) else None
        if kind == "pf-name-input":
            name = (value or "").strip()[:60] or "Untitled portfolio"
            if name != p["name"]:
                p["name"], changed = name, True
        elif kind == "pf-cash-input":
            v = _pf_number(value)
            if v is not None and v >= 0 and abs(v - p["cash"]) > _PF_SAME_VALUE:
                p["cash"], changed = round(v, 2), True
                if v > 0:
                    p["uc"] = True
        elif kind == "pf-target" and holding(t):
            v = min(max(_pf_number(value) or 0.0, 0.0), 100.0)
            h = holding(t)
            if abs(v - h["target"]) > _PF_SAME_VALUE:
                h["target"], changed = v, True
        elif kind == "pf-tx-save" and value:
            err = _pf_save_trade(p, {"ctx": tx_ctx, "kind": tx_kind, "unit": tx_unit, "date": tx_date,
                                     "price": tx_price, "qty": tx_qty, "cash": tx_cash})
            if err:
                out["tx_msg"] = err
            else:
                changed = True
                out["modal"], out["tx_msg"] = _PF_HIDDEN, ""
        elif kind == "pf-tx-del" and value and holding(t):
            h = holding(t)
            kept = [x for x in h["tx"] if x["id"] != cid["id"]]
            if len(kept) != len(h["tx"]):
                err = _pf_oversold_message(t, {**h, "tx": kept})
                if err:
                    out["note"] = (f"Can't delete that buy: later sales need its shares. {err} "
                                   "Delete or edit the sale first.")
                    out["note_error"] = True
                else:
                    h["tx"], changed = kept, True
        elif kind in ("pf-remove", "pf-remove-empty") and value and holding(t):
            p["holdings"] = [h for h in p["holdings"] if h["t"] != t]
            changed = True
        elif kind in ("pf-watch-input", "pf-watch-suggest") and value:
            ticker, quote_or_msg = (_pf_resolve_ticker(watch_text) if kind == "pf-watch-input"
                                    else _pf_resolve_ticker(t))
            if ticker:
                if ticker in held():
                    out["watch_msg"] = f"{ticker} is already in Holdings"
                else:
                    if ticker not in watch_all():
                        p["watch"].append(ticker)
                        changed = True
                    out["watch_value"], out["watch_msg"] = "", ""
            elif quote_or_msg:
                out["watch_msg"] = quote_or_msg
        elif kind == "pf-watch-remove" and value and t in watch_all():
            if t in p["watch"]:
                p["watch"] = [w for w in p["watch"] if w != t]
                changed = True
            # A sidebar watchlist stock comes off the sidebar watchlist too.
            if t in _sidebar_watch_tickers(sidebar_items):
                sidebar_items = [i for i in sidebar_items
                                 if not (i.get("kind") == "company" and str(i.get("key") or "").strip().upper() == t)]
                out["watchlist"] = _commit_watchlist(sidebar_items)
        elif kind == "pf-delete-confirm" and value:
            portfolios = [x for x in portfolios if x["id"] != p["id"]]
            out["active"] = portfolios[0]["id"] if portfolios else None
            changed = True
            break

    if not changed and all(v is no_update for v in out.values()):
        raise PreventUpdate
    store = _commit_portfolios(portfolios) if changed else no_update
    note_style = (no_update if out["note"] is no_update
                  else {**_PF_NOTE_STYLE, "color": "var(--down)"} if out.get("note_error") else _PF_NOTE_STYLE)
    return (store, out["active"], out["watch_value"], out["watch_msg"], out["note"], note_style, out["watchlist"],
            out["modal"], out["tx_msg"])


# Dismissed by its ×, or by switching portfolio -- except when the switch
# came with a note for the portfolio being switched to (add_to_list sets
# pf-note-owner in the same response, so it's already in place here).
@app.callback(
    Output("pf-note", "style", allow_duplicate=True),
    Output("pf-note-owner", "data"),
    Input("pf-note-dismiss", "n_clicks"),
    Input("active-portfolio", "data"),
    State("pf-note-owner", "data"),
    prevent_initial_call=True,
)
def hide_portfolio_note(_n, active, owner):
    if ctx.triggered_id == "active-portfolio" and owner and active == owner:
        raise PreventUpdate
    return _PF_HIDDEN, None


# The portfolio name is read-only until Rename is clicked; Rename then reads
# Save. Enter, blur or Save end the edit (dcc.Input's debounce commits the
# value on Enter/blur, and edit_portfolio saves it). custom.js does the
# focusing: on Rename it unlocks the field itself too (so a phone keyboard
# opens on that tap) and selects the name; on Save it blurs the field, having
# kept the Save mousedown from blurring it first -- otherwise this callback
# would see the blur end the edit and then the click start a new one.
app.clientside_callback(
    """
    function(_renameClicks, _blurs, _submits, readOnly) {
        // Any of the triggers, not just the first: pressing Rename while the
        // (read-only) name has focus blurs it, and Dash can hand both
        // changes to one call.
        const triggered = window.dash_clientside.callback_context.triggered || [];
        const clicked = triggered.some(function (t) { return t.prop_id === "pf-rename-btn.n_clicks"; });
        const editing = clicked && readOnly !== false;
        return [!editing, %s + (editing ? " editing" : ""), editing ? "Save" : "Rename"];
    }
    """ % json.dumps(_PF_NAME_CLASS),
    Output("pf-name-input", "readOnly"),
    Output("pf-name-input", "className"),
    Output("pf-rename-btn", "children"),
    Input("pf-rename-btn", "n_clicks"),
    Input("pf-name-input", "n_blur"),
    Input("pf-name-input", "n_submit"),
    State("pf-name-input", "readOnly"),
    prevent_initial_call=True,
)


# Fills the Portfolio panel. Only while it's open -- opening it (its style
# changing) renders it fresh, so nothing is fetched for visitors who never
# look at it.
@app.callback(
    Output("pf-body", "style"),
    Output("pf-empty", "style"),
    Output("pf-name-input", "value"),
    Output("pf-name-input", "size"),
    Output("pf-subtitle", "children"),
    Output("pf-stats", "children"),
    Output("pf-alloc-bar", "children"),
    Output("pf-alloc-legend", "children"),
    Output("pf-alloc-note", "children"),
    Output("pf-alloc-note", "style"),
    Output("pf-open-rows", "children"),
    Output("pf-tab-open", "children"),
    Output("pf-tab-closed", "children"),
    Output("pf-tab-all", "children"),
    Output("pf-tab-div", "children"),
    Output("pf-watch-count", "children"),
    Output("pf-watch-rows", "children"),
    Output("pf-activity", "children"),
    Output("pf-overlap", "children"),
    Input("portfolios-store", "data"),
    Input("active-portfolio", "data"),
    Input("portfolio-panel", "style"),
    Input("watchlist-refresh", "n_intervals"),
    Input("watchlist-store", "data"),
    State("pf-expanded", "data"),
)
def render_portfolio(portfolios, active_id, panel_style, _n, watch_items, expanded):
    if not _pf_panel_open(panel_style):
        raise PreventUpdate
    p = _pf_find(accounts.clean_portfolios(portfolios), active_id)
    if p is None:
        return (_PF_HIDDEN, {"display": "block"}) + (no_update,) * 17
    tickers = [h["t"] for h in p["holdings"]]
    watch = _pf_watch_tickers(p, watch_items)
    quotes = fetch_quotes(tickers + watch) if tickers or watch else {}
    hists = portfolio_data.histories(p)
    rows, totals = portfolio_data.position_rows(p, quotes, hists)
    held = [r["t"] for r in rows if r["status"] in ("open", "empty")]
    titles = _pf_ticker_titles()
    index = portfolio_data.holders_index(load_ticker_map(_session))
    congress = portfolio_data.congress_trades(held + watch)
    bar, legend, alloc_note, alloc_note_style = _pf_allocation(rows, totals)
    n_open = sum(1 for r in rows if r["status"] in ("open", "empty"))
    n_closed = sum(1 for r in rows if r["status"] == "closed")
    n_tx = sum(len(r["lots"]) for r in rows)
    subtitle = f"Portfolio · {n_open} holding{'s' if n_open != 1 else ''} · prices delayed up to 15 min"
    watch_n = len(watch)

    def tab_label(label, n):
        return [label, html.Span(f" {n}", style={"fontFamily": _MONO, "opacity": "0.6"})] if n else label

    return (
        {"display": "flex", "flexDirection": "column", "gap": "24px"}, _PF_HIDDEN,
        p["name"], str(max(len(p["name"]), 4)), subtitle,
        _pf_stat_tiles(totals),
        bar, legend, alloc_note, alloc_note_style,
        _pf_open_table(rows, totals, titles, _pf_insights(
            [r["t"] for r in rows if r["status"] == "open" and f"{r['t']}|o" in set(expanded or [])],
            index, titles)),
        tab_label("Open", n_open), tab_label("Closed", n_closed), tab_label("Transactions", n_tx),
        tab_label("Dividends", sum(len(r["div_events"]) for r in rows)),
        f"{watch_n} not yet held" if watch_n else "",
        _pf_watch_rows(watch, quotes, titles, index, congress),
        _pf_activity(held, index, congress),
        _pf_overlap(rows, index),
    )


@app.callback(
    Output("pf-closed-rows", "children"),
    Output("pf-all-rows", "children"),
    Output("pf-div-rows", "children"),
    Input("pf-tab", "data"),
    Input("portfolios-store", "data"),
    Input("active-portfolio", "data"),
    Input("portfolio-panel", "style"),
    Input("watchlist-refresh", "n_intervals"),
)
def render_portfolio_tab(tab, portfolios, active_id, panel_style, _n):
    """The Closed / Transactions / Dividends table, built only while its tab
    is shown; the others are emptied. The Open table is render_portfolio's."""
    if not _pf_panel_open(panel_style):
        raise PreventUpdate
    if tab not in ("closed", "all", "div"):
        # Back on Open: drop the hidden tables once, then nothing to do.
        if ctx.triggered_id == "pf-tab":
            return [], [], []
        raise PreventUpdate
    p = _pf_find(accounts.clean_portfolios(portfolios), active_id)
    if p is None:
        return [], [], []
    tickers = [h["t"] for h in p["holdings"]]
    quotes = fetch_quotes(tickers) if tickers else {}
    rows, totals = portfolio_data.position_rows(p, quotes, portfolio_data.histories(p))
    titles = _pf_ticker_titles()
    table = {"closed": lambda: _pf_closed_table(rows, titles), "all": lambda: _pf_tx_table(rows, titles),
             "div": lambda: _pf_dividends_table(rows, totals, titles)}[tab]()
    return tuple(table if k == tab else [] for k in ("closed", "all", "div"))


def _pf_insight_inputs(p):
    """rows, totals, hists and profiles (open holdings + SPY) for the
    insight callbacks -- all cached after a portfolio's first look."""
    tickers = [h["t"] for h in p["holdings"]]
    hists = portfolio_data.histories(p)
    rows, totals = portfolio_data.position_rows(p, fetch_quotes(tickers) if tickers else {}, hists)
    held = [r["t"] for r in rows if r["status"] == "open"]
    profs = portfolio_data.profiles(held + [portfolio_data.BENCH_SECTORS_FROM])
    return rows, totals, hists, profs


@app.callback(
    *[Output(f"pf-alloc-view-{k}", "children") for k, _label in _PF_ALLOC_VIEWS if k != "holdings"],
    Input("pf-alloc-view", "data"),
    Input("portfolios-store", "data"),
    Input("active-portfolio", "data"),
    Input("portfolio-panel", "style"),
    Input("watchlist-refresh", "n_intervals"),
)
def render_portfolio_alloc_view(view, portfolios, active_id, panel_style, _n):
    """The Allocation card's Sector / Industry / Type / Inside ETFs view --
    only the one picked; the others are emptied (every component on the
    page slows the browser's re-renders)."""
    keys = [k for k, _label in _PF_ALLOC_VIEWS if k != "holdings"]
    if not _pf_panel_open(panel_style):
        raise PreventUpdate
    if view not in keys:
        if ctx.triggered_id == "pf-alloc-view":
            return tuple(_pf_loading_text() for _k in keys)
        raise PreventUpdate
    p = _pf_find(accounts.clean_portfolios(portfolios), active_id)
    if p is None:
        raise PreventUpdate
    rows, totals, _hists, profs = _pf_insight_inputs(p)
    views = portfolio_data.allocation_views(rows, totals, profs)
    built = dict(zip(keys, _pf_alloc_views(views, portfolio_data.bench_sectors(), _pf_ticker_titles())))
    return tuple(built[k] if k == view else _pf_loading_text() for k in keys)


@app.callback(
    Output("pf-alloc-wrap-inside", "style"),
    Output("pf-risk", "children"),
    Output("pf-calendar", "children"),
    Input("portfolios-store", "data"),
    Input("active-portfolio", "data"),
    Input("portfolio-panel", "style"),
    Input("watchlist-refresh", "n_intervals"),
)
def render_portfolio_insights(portfolios, active_id, panel_style, _n):
    """Risk notes and the calendar (and whether Inside ETFs applies).
    Separate from render_portfolio because they need each holding's profile
    (stock_price.fetch_profile): a Yahoo call per ticker the first time,
    cached for hours after -- the rest of the page doesn't wait for it."""
    if not _pf_panel_open(panel_style):
        raise PreventUpdate
    p = _pf_find(accounts.clean_portfolios(portfolios), active_id)
    if p is None:
        raise PreventUpdate
    rows, totals, hists, profs = _pf_insight_inputs(p)
    bench = portfolio_data.bench_sectors()
    views = portfolio_data.allocation_views(rows, totals, profs)
    notes = portfolio_data.risk_notes(rows, totals, views, profs, bench)
    return (None if views["inside"] is not None else _PF_HIDDEN,
            _pf_risk_notes(notes, rows), _pf_calendar(portfolio_data.calendar(rows, profs, hists)))


def _pf_insight_data(t, index):
    """Everything a holding's details show, fetched side by side (each
    piece cached: profile and analysts for hours, earnings for 6 hours)."""
    def earnings():
        try:
            return fetch_earnings_history(t)
        except PriceDataError:
            return None

    def split():
        try:
            return fetch_analyst_split(t)
        except Exception:  # noqa: BLE001 -- best-effort, like the overview's
            return None

    prof = fetch_profile(t)
    split_v = earn_v = None
    if prof and not portfolio_data.is_fund(prof):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            split_f, earn_f = pool.submit(split), pool.submit(earnings)
            split_v, earn_v = split_f.result(), earn_f.result()
    price = (fetch_quotes([t]).get(t) or {}).get("price")
    funds = sorted(((cik, index.names.get(cik, cik), w[t]) for cik, w in index.weights.items() if t in w),
                   key=lambda f: -f[2])
    trades = portfolio_data.congress_trades([t]).get(t, [])
    return prof, price, split_v, earn_v, funds, index.holder_counts.get(t, 0), trades


def _pf_insights(tickers, index, titles):
    """{ticker: details component} for `tickers`, fetched side by side."""
    if not tickers:
        return {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(tickers))) as pool:
        data = dict(zip(tickers, pool.map(lambda t: _pf_insight_data(t, index), tickers)))
    return {t: _pf_insight(t, *d, titles) for t, d in data.items()}


@app.callback(
    Output({"type": "pf-insight", "t": ALL, "v": ALL}, "children"),
    Output({"type": "pf-insight", "t": ALL, "v": ALL}, "className"),
    Input("pf-expanded", "data"),
    State({"type": "pf-insight", "t": ALL, "v": ALL}, "className"),
)
def render_portfolio_insight(expanded, classes):
    """Fills in the details of a row when it's opened -- only rows that are
    open and not filled yet, so a page doesn't fetch details nobody looks
    at, and opening a second row doesn't resend the first."""
    outs = ctx.outputs_list[0] if ctx.outputs_list else []
    opened = set(expanded or [])
    want = [o["id"]["t"] for o, cls in zip(outs, classes or [])
            if f"{o['id']['t']}|{o['id']['v']}" in opened and "filled" not in (cls or "")]
    if not want:
        raise PreventUpdate
    made = _pf_insights(want, portfolio_data.holders_index(load_ticker_map(_session)), _pf_ticker_titles())
    return ([made.get(o["id"]["t"], no_update) for o in outs],
            ["pf-insight-wrap filled" if o["id"]["t"] in made else no_update for o in outs])


app.clientside_callback(
    """
    function() {
        const trig = window.dash_clientside.callback_context.triggered_id;
        const keys = %s;
        if (!trig) { return Array(keys.length * 2 + 1).fill(window.dash_clientside.no_update); }
        const key = trig.replace("pf-alloc-btn-", "");
        const on = %s, off = %s, shown = {display: "flex", flexDirection: "column", gap: "12px"};
        return [key].concat(keys.map(function (k) { return k === key ? on : off; }))
            .concat(keys.map(function (k) { return k === key ? shown : {display: "none"}; }));
    }
    """ % (json.dumps([k for k, _l in _PF_ALLOC_VIEWS]),
           json.dumps(_pf_segment_style(True, "12px", "4px 10px")),
           json.dumps(_pf_segment_style(False, "12px", "4px 10px"))),
    Output("pf-alloc-view", "data"),
    *[Output(f"pf-alloc-btn-{k}", "style") for k, _l in _PF_ALLOC_VIEWS],
    *[Output(f"pf-alloc-view-{k}", "style") for k, _l in _PF_ALLOC_VIEWS],
    *[Input(f"pf-alloc-btn-{k}", "n_clicks") for k, _l in _PF_ALLOC_VIEWS],
    prevent_initial_call=True,
)

# Switching portfolios: show "Loading…" in the insight sections until
# render_portfolio_insights answers, not the last portfolio's.
app.clientside_callback(
    """
    function() {
        const loading = {type: "Div", namespace: "dash_html_components",
                         props: {children: "Loading…", className: "pf-loading-text",
                                 style: {fontSize: "12px", color: "var(--body-text)"}}};
        const padded = {type: "Div", namespace: "dash_html_components",
                        props: {children: "Loading…", className: "pf-loading-text",
                                style: {fontSize: "12px", color: "var(--body-text)", padding: "16px 20px"}}};
        return [loading, loading, loading, loading, loading, padded];
    }
    """,
    *[Output(f"pf-alloc-view-{k}", "children", allow_duplicate=True) for k, _l in _PF_ALLOC_VIEWS
      if k != "holdings"],
    Output("pf-risk", "children", allow_duplicate=True),
    Output("pf-calendar", "children", allow_duplicate=True),
    Input("active-portfolio", "data"),
    prevent_initial_call=True,
)


app.clientside_callback(
    """
    function() {
        const nu = window.dash_clientside.no_update;
        const trig = window.dash_clientside.callback_context.triggered_id;
        const keys = %s;
        if (!trig) { return Array(keys.length + 1).fill(nu); }
        const key = trig.replace("pf-range-", "");
        const on = %s, off = %s;
        return [key].concat(keys.map(function (k) { return k === key ? on : off; }));
    }
    """ % (json.dumps([k for k, _ in _PF_RANGES]), json.dumps(_pf_range_style(True)),
           json.dumps(_pf_range_style(False))),
    Output("pf-range", "data"),
    *[Output(f"pf-range-{k}", "style") for k, _ in _PF_RANGES],
    *[Input(f"pf-range-{k}", "n_clicks") for k, _ in _PF_RANGES],
    prevent_initial_call=True,
)


@app.callback(
    Output("pf-value-chart", "figure"),
    Output("pf-value-chart", "style"),
    Output("pf-chart-empty", "style"),
    Output("pf-chart-label", "children"),
    Output("pf-chart-value", "children"),
    Output("pf-chart-change", "children"),
    Output("pf-chart-change", "style"),
    Output("pf-chart-bench", "children"),
    Output("pf-chart-high", "children"),
    Output("pf-chart-low", "children"),
    Output("pf-chart-caption", "style"),
    Output("pf-chart-loading", "style"),
    Output("pf-chart-empty", "children"),
    Output("pf-chart-caption", "children"),
    Output("pf-perf-range", "children"),
    Output("pf-perf-body", "children"),
    Input("portfolios-store", "data"),
    Input("active-portfolio", "data"),
    Input("pf-range", "data"),
    Input("portfolio-panel", "style"),
    Input("theme-store", "data"),
    Input("viewport-is-mobile", "data"),
)
def update_portfolio_chart(portfolios, active_id, range_key, panel_style, theme, mobile):
    if not _pf_panel_open(panel_style):
        raise PreventUpdate
    p = _pf_find(accounts.clean_portfolios(portfolios), active_id)
    if p is None:
        raise PreventUpdate
    range_key = range_key or _PF_DEFAULT_RANGE
    phrase = _PF_RANGE_PHRASE.get(range_key, "")
    intraday = range_key in portfolio_data.INTRADAY_RANGES
    traded = [h["t"] for h in p["holdings"] if h["tx"]]
    quotes = fetch_quotes([h["t"] for h in p["holdings"]]) if p["holdings"] else {}
    start = portfolio_data.range_start(range_key)
    hists = portfolio_data.histories(p, extra_since=start)
    rows, totals = portfolio_data.position_rows(p, quotes, hists)
    # The benchmark from the range's start, or (Max) the first trade.
    first_trade = min((l["d"] for r in rows for l in r["lots"] if l["d"]), default=None)
    bench_hist = portfolio_data.history(portfolio_data.BENCHMARK, (start - timedelta(days=10)) if start
                                        else first_trade) if traded else None
    intra = (portfolio_data.intraday(traded + [portfolio_data.BENCHMARK], range_key)
             if intraday and traded else {})
    perf = portfolio_data.performance(p, range_key, hists, bench_hist=bench_hist, intraday_prices=intra,
                                      bench_intraday=intra.get(portfolio_data.BENCHMARK))
    perf_body = _pf_performance_body(perf, totals["irr"], range_key)
    chart_style = {"height": "240px"}
    caption_style = {"fontSize": "11px", "color": "var(--body-text)", "lineHeight": "1.5"}
    # The chart is the holdings; cash has no history to draw.
    label = "Holdings value" if totals["cash"] else "Portfolio value"
    frame = perf["frame"] if perf else None
    if frame is None or len(frame) < 2:
        empty_style = {"height": "240px", "display": "flex", "alignItems": "center", "justifyContent": "center",
                       "fontSize": "13px", "color": "var(--body-text)", "textAlign": "center", "padding": "0 20px"}
        # One point (or none) with trades: everything was bought after the
        # last close Yahoo has, or it was all sold before this range.
        empty_text = ("Record a buy to see portfolio value over time." if not traded
                      else "Bought today — the chart starts after the next market close."
                      if frame is not None and len(frame) and not intraday
                      else "Nothing held in this period." if totals["bought"]
                      else "No price history available for these holdings yet.")
        return (_empty_portfolio_figure(theme), _PF_HIDDEN, empty_style, label, _pf_usd(totals["holdings_value"]),
                "", {}, "", "—", "—", _PF_HIDDEN, _PF_HIDDEN, empty_text, no_update, phrase, perf_body)
    # The headline: what the holdings made over the range (value change +
    # dividends - money put in), and that gain over the starting value
    # plus money added (see _pf_range_returns).
    change = perf["gain"]
    ret, b = _pf_range_returns(perf)
    since = perf["since"]
    when = (f"since you first bought ({_pf_day(since)})" if since and not intraday else phrase)
    # Each in its own color: they share a sign except in
    # _pf_range_returns's time-weighted fallback.
    change_text = [
        html.Span(_pf_signed_usd(change) if abs(change) >= 0.5 else "$0", style={"color": _pf_tone(change)}),
        " (", html.Span(_pf_signed_pct(ret), style={"color": _pf_tone(ret)}), f") {when}",
    ]
    if perf["dividends"] >= 0.5:
        change_text.append(f" · incl. {_pf_usd(perf['dividends'])} dividends")
    bench_line = ""
    if b is not None:
        diff = ret - b
        bench_line = html.Span([
            html.Span(className="pf-legend-line bench", style={"display": "inline-block", "marginRight": "6px",
                                                                "verticalAlign": "middle"}),
            "S&P 500 ", html.Span(_pf_signed_pct(b), style={"fontFamily": _MONO, "color": _pf_tone(b)}),
            " · you're " if abs(diff) >= 0.05 else " · level with it",
            html.Span(f"{abs(diff):.1f} pts {'ahead' if diff > 0 else 'behind'}",
                      style={"fontFamily": _MONO, "color": _pf_tone(diff)}) if abs(diff) >= 0.05 else "",
        ])
    caption = ("Dashed line: net money put in (buys minus sales). Dotted: the same money put into the S&P 500 "
               "(SPY) on the same days instead. The % is the gain over what you had in at the start plus "
               "money you added.")
    if intraday:
        caption += " Today's and this week's charts use 5- and 15-minute prices."
    undated = [r["t"] for r in rows if r["undated"]]
    if undated:
        caption += (f" {_pf_join(undated)} {'has' if len(undated) == 1 else 'have'} a buy with no date, so "
                    f"{'it counts' if len(undated) == 1 else 'they count'} from the start of the period — "
                    f"add the date in Holdings for an accurate chart.")
    return (build_portfolio_figure(frame, ret, theme or "dark", bool(mobile), range_key), chart_style,
            _PF_HIDDEN, label, _pf_usd(totals["holdings_value"]), change_text,
            {"fontFamily": _MONO, "fontSize": "13px", "color": "var(--body-text)"}, bench_line,
            _pf_usd(float(frame["value"].max())), _pf_usd(float(frame["value"].min())), caption_style, _PF_HIDDEN,
            no_update, caption, phrase, perf_body)


def _pf_join(tickers, most=3):
    """"AAPL", "AAPL and MSFT", "AAPL, MSFT and NVDA", "AAPL, MSFT, NVDA and 2 more"."""
    if len(tickers) <= most:
        return " and ".join([", ".join(tickers[:-1]), tickers[-1]]) if len(tickers) > 1 else tickers[0]
    return f"{', '.join(tickers[:most])} and {len(tickers) - most} more"


# Puts the loading spinner back over the value chart the moment something
# that means fetching new price history happens -- a range click, another
# portfolio, opening the view -- until update_portfolio_chart (sent off by
# the same change) hides it. Not on edits to the open portfolio: the chart
# just redraws then, and a spinner on every keystroke-sized change would flicker.
app.clientside_callback(
    """
    function(_range, _active, panelStyle) {
        const trig = window.dash_clientside.callback_context.triggered_id;
        if (trig === "portfolio-panel" && !(panelStyle && panelStyle.display === "block")) {
            return window.dash_clientside.no_update;
        }
        return {display: "flex"};
    }
    """,
    Output("pf-chart-loading", "style", allow_duplicate=True),
    Input("pf-range", "data"),
    Input("active-portfolio", "data"),
    Input("portfolio-panel", "style"),
    prevent_initial_call=True,
)


@app.callback(
    Output("pf-add-suggestions", "children"),
    Output("pf-watch-suggestions", "children"),
    Input("pf-add-input", "value"),
    Input("pf-watch-input", "value"),
    Input("portfolios-store", "data"),
    Input("active-portfolio", "data"),
    Input("portfolio-panel", "style"),
    State("watchlist-store", "data"),
)
def update_portfolio_suggestions(add_text, watch_text, portfolios, active_id, panel_style, watch_items):
    if not _pf_panel_open(panel_style):
        raise PreventUpdate
    p = _pf_find(accounts.clean_portfolios(portfolios), active_id)
    if p is None:
        raise PreventUpdate
    held = {h["t"] for h in p["holdings"]}
    trig = ctx.triggered_id
    # Buying more of a held stock is fine, so only the before-typing list
    # (most held by tracked funds) leaves out what's already held.
    add = (_pf_suggestions_dropdown(add_text, set() if (add_text or "").strip() else held, "pf-add-suggest")
           if trig != "pf-watch-input" else no_update)
    watch = (_pf_suggestions_dropdown(watch_text, held | set(_pf_watch_tickers(p, watch_items)), "pf-watch-suggest")
             if trig != "pf-add-input" else no_update)
    return add, watch


# --- Trade dialog ---------------------------------------------------------------
# One dialog records every buy and sale (and edits one). Opening it fills in
# the stock, today's date and price, and what's held; pf-tx-ctx carries that
# for the clientside preview. Picking a date fills in that day's close
# (fill_trade_price). Saving is edit_portfolio's (_pf_save_trade), so
# portfolios-store keeps a single writer.

def _pf_split_note(t, day):
    """A line for the dialog when `t` has split since `day`: its numbers
    are in today's share terms."""
    if day is None or day >= date.today():
        return ""
    splits = portfolio_data.splits_after(t, day)
    if not splits:
        return ""
    def ratio(r):
        return f"{r:g}-for-1" if r >= 1 else f"1-for-{1 / r:g}"
    listed = ", ".join(f"{ratio(r)} on {_pf_day(d)}" for d, r in splits)
    return (f"{t} has split since then ({listed}). Enter shares and price in today's terms, after the split — "
            f"the way your broker shows them now.")


@app.callback(
    Output("pf-tx-ctx", "data"),
    Output("pf-tx-modal", "style", allow_duplicate=True),
    Output("pf-tx-kind", "data", allow_duplicate=True),
    Output("pf-tx-unit", "data", allow_duplicate=True),
    Output("pf-tx-date", "date"),
    Output("pf-tx-price", "value", allow_duplicate=True),
    Output("pf-tx-qty", "value", allow_duplicate=True),
    Output("pf-tx-cash", "value"),
    Output("pf-tx-split", "children", allow_duplicate=True),
    Output("pf-tx-msg", "children", allow_duplicate=True),
    Output("pf-add-input", "value"),
    Output("pf-add-msg", "children"),
    Input({"type": "pf-tx-open", "t": ALL, "k": ALL, "v": ALL}, "n_clicks"),
    Input({"type": "pf-tx-edit", "t": ALL, "id": ALL, "v": ALL}, "n_clicks"),
    Input("pf-add-input", "n_submit"),
    Input({"type": "pf-add-suggest", "t": ALL}, "n_clicks"),
    State("portfolios-store", "data"),
    State("active-portfolio", "data"),
    State("pf-add-input", "value"),
    prevent_initial_call=True,
)
def open_trade_dialog(_open, _edit, _submit, _suggest, local, active_id, add_text):
    # Pattern-matched buttons fire with 0 clicks whenever the rows re-render.
    if not ctx.triggered or not ctx.triggered[0]["value"]:
        raise PreventUpdate
    trig = ctx.triggered_id
    p = _pf_find(accounts.clean_portfolios(local), active_id)
    if p is None:
        raise PreventUpdate
    add_value = add_msg = no_update
    edit_id, kind = None, "b"
    if trig == "pf-add-input" or trig["type"] == "pf-add-suggest":
        t, quote_or_msg = _pf_resolve_ticker(add_text if trig == "pf-add-input" else trig["t"])
        if not t:
            if quote_or_msg:
                return (no_update,) * 11 + (quote_or_msg,)
            raise PreventUpdate
        add_value, add_msg = "", ""
    elif trig["type"] == "pf-tx-open":
        t, kind = trig["t"], trig["k"]
    else:
        t, edit_id = trig["t"], trig["id"]
    h = next((x for x in p["holdings"] if x["t"] == t), None)
    days = [d for tx in (h["tx"] if h else []) for d in (portfolio_data.parse_day(tx["d"]),
                                                          portfolio_data.parse_day(tx["sd"])) if d]
    hist = portfolio_data.history(t, min(days)) if days else None
    lots = portfolio_data.lots(h, hist) if h else []
    lot = next((l for l in lots if l["id"] == edit_id), None)
    if edit_id and lot is None:
        raise PreventUpdate
    before = portfolio_data.replay([l for l in lots if l["id"] != edit_id])
    held = before["shares"]
    quote_px = (fetch_quotes([t]).get(t) or {}).get("price")
    if lot:
        kind, day = lot["k"], lot["d"] or date.today()
        price, qty = round(lot["px"], 4), round(lot["sh"], 6)
        fill_px, fill_label = None, ""
    else:
        if kind == "s" and held <= 0:
            kind = "b"
        day, price, qty = date.today(), round(quote_px, 2) if quote_px else None, None
        fill_px, fill_label = price, "Latest price"
    tctx = {"t": t, "name": _pf_short_name(_pf_ticker_titles().get(t, ""), 40), "held": held,
            "avg": before["cost"] / held if held > 0 else None, "cash": p["cash"], "edit": edit_id,
            "fill_day": day.isoformat(), "fill_px": fill_px, "fill_label": fill_label}
    return (tctx, {"display": "flex"}, kind, "sh", day.isoformat(), price, qty,
            ["on"] if p["uc"] and not edit_id else [], _pf_split_note(t, day), "", add_value, add_msg)


@app.callback(
    Output("pf-tx-price", "value", allow_duplicate=True),
    Output("pf-tx-ctx", "data", allow_duplicate=True),
    Output("pf-tx-split", "children", allow_duplicate=True),
    Input("pf-tx-date", "date"),
    State("pf-tx-ctx", "data"),
    prevent_initial_call=True,
)
def fill_trade_price(day_value, tctx):
    """A new trade date fills in that day's real close (the user changes
    it if they paid something else)."""
    day = portfolio_data.parse_day(day_value)
    if not tctx or day is None or day_value == tctx.get("fill_day"):
        raise PreventUpdate
    close = portfolio_data.close_on(tctx["t"], day)
    note = _pf_split_note(tctx["t"], day)
    if close is None:
        return no_update, {**tctx, "fill_day": day_value}, note
    px = round(close, 2)
    return px, {**tctx, "fill_day": day_value, "fill_px": px, "fill_label": f"Close on {_pf_day(day)}"}, note


# Buy / Sell, Shares / $ (converting what's typed at the price), Sell all.
app.clientside_callback(
    """
    function(_b, _s, _ush, _uusd, _all, kind, unit, qty, price, c) {
        const nu = window.dash_clientside.no_update;
        const trig = window.dash_clientside.callback_context.triggered_id;
        const held = (c && c.held) || 0;
        const px = parseFloat(price), q = parseFloat(qty);
        if (trig === "pf-tx-buy") { return ["b", nu, nu]; }
        if (trig === "pf-tx-sell") { return held > 0 ? ["s", nu, nu] : [nu, nu, nu]; }
        if (trig === "pf-tx-all") { return ["s", "sh", +held.toFixed(6)]; }
        if (trig === "pf-tx-unit-sh" && unit !== "sh") {
            return [nu, "sh", (q > 0 && px > 0) ? +(q / px).toFixed(4) : qty];
        }
        if (trig === "pf-tx-unit-usd" && unit !== "usd") {
            return [nu, "usd", (q > 0 && px > 0) ? +(q * px).toFixed(2) : qty];
        }
        return [nu, nu, nu];
    }
    """,
    Output("pf-tx-kind", "data", allow_duplicate=True),
    Output("pf-tx-unit", "data", allow_duplicate=True),
    Output("pf-tx-qty", "value", allow_duplicate=True),
    Input("pf-tx-buy", "n_clicks"),
    Input("pf-tx-sell", "n_clicks"),
    Input("pf-tx-unit-sh", "n_clicks"),
    Input("pf-tx-unit-usd", "n_clicks"),
    Input("pf-tx-all", "n_clicks"),
    State("pf-tx-kind", "data"),
    State("pf-tx-unit", "data"),
    State("pf-tx-qty", "value"),
    State("pf-tx-price", "value"),
    State("pf-tx-ctx", "data"),
    prevent_initial_call=True,
)


# Everything in the dialog that follows from what's typed: the title,
# what's held, the toggles' look, "15 shares x $455.00 = $6,825.00" with the
# realized gain (a sale) or new average cost (a buy), the cash box's label,
# and whether Save can be pressed.
app.clientside_callback(
    """
    function(kind, unit, qty, price, cash, c) {
        c = c || {};
        const buyOn = %(buy_on)s, sellOn = %(sell_on)s, off = %(off)s, onSm = %(on_sm)s, offSm = %(off_sm)s,
              btn = %(btn)s;
        const usd = function (v) {
            return (v < 0 ? "−$" : "$") + Math.abs(v).toLocaleString("en-US",
                {minimumFractionDigits: 2, maximumFractionDigits: 2});
        };
        const signed = function (v) { return (v > 0.005 ? "+" : "") + usd(v); };
        const sh = function (v) {
            return v.toLocaleString("en-US", {maximumFractionDigits: Math.abs(v - Math.round(v)) < 5e-5 ? 0 : 4});
        };
        const div = function (children, style) {
            return {type: "Div", namespace: "dash_html_components", props: {children: children, style: style || {}}};
        };
        const sell = kind === "s", held = c.held || 0, editing = !!c.edit;
        const px = parseFloat(price), q = parseFloat(qty);
        const shares = (q > 0 && px > 0) ? (unit === "usd" ? q / px : q) : 0;
        const amount = shares * px;
        const over = sell && shares > held + 1e-6;
        let preview = [div("Enter a price and quantity", {color: "var(--body-text)"})];
        if (shares > 0) {
            preview = [div(sh(shares) + " share" + (shares === 1 ? "" : "s") + " × " + usd(px) + " = " + usd(amount),
                           {fontFamily: "'IBM Plex Mono', monospace", color: "var(--text)"})];
            if (over) {
                preview.push(div("You hold only " + sh(held) + " share" + (held === 1 ? "" : "s") + ".",
                                 {color: "var(--down)"}));
            } else if (sell && c.avg) {
                const gain = shares * (px - c.avg);
                preview.push(div("Realized gain " + signed(gain) + " vs your average cost of " + usd(c.avg),
                                 {color: gain > 0.005 ? "var(--up)" : gain < -0.005 ? "var(--down)" : "var(--body-text)"}));
            } else if (!sell && held > 0 && c.avg) {
                const newAvg = (held * c.avg + amount) / (held + shares);
                preview.push(div("New average cost " + usd(newAvg) + " on " + sh(held + shares) + " shares",
                                 {color: "var(--body-text)"}));
            }
        }
        const avail = c.cash || 0;
        const cashLabel = sell ? "Add the proceeds to cash"
            : (avail > 0 ? "Pay from cash — " + usd(avail) + " available" + (amount > avail ? " (uses all of it)" : "")
                         : "Pay from cash (none recorded)");
        const heldText = held > 0
            ? "You hold " + sh(held) + " share" + (held === 1 ? "" : "s") + (c.avg ? " · avg cost " + usd(c.avg) : "")
            : (editing ? "" : "Not held yet");
        const filled = c.fill_px != null && Math.abs(px - c.fill_px) < 0.005;
        const ready = shares > 0 && !over;
        return [
            editing ? "Edit transaction" : (sell ? "Record a sale" : "Record a buy"),
            (c.t || "") + (c.name ? " · " + c.name : ""),
            heldText,
            sell ? off : buyOn, sell ? sellOn : off,
            unit === "usd" ? offSm : onSm, unit === "usd" ? onSm : offSm,
            unit === "usd" ? "$" : "", unit === "usd" ? "" : "shares",
            Object.assign({}, btn, {display: sell && held > 0 ? "block" : "none"}),
            preview,
            filled ? c.fill_label : "",
            [{label: cashLabel, value: "on"}],
            {display: editing ? "none" : "block"},
            editing ? "Save changes" : (sell ? "Add sale" : "Add buy"),
            !ready,
        ];
    }
    """ % {"buy_on": json.dumps(_pf_kind_style("b", True)), "sell_on": json.dumps(_pf_kind_style("s", True)),
           "off": json.dumps(_pf_segment_style(False)),
           "on_sm": json.dumps(_pf_segment_style(True, "12px", "3px 9px")),
           "off_sm": json.dumps(_pf_segment_style(False, "12px", "3px 9px")),
           "btn": json.dumps(_PF_SECONDARY_BTN_STYLE)},
    Output("pf-tx-title", "children"),
    Output("pf-tx-stock", "children"),
    Output("pf-tx-held", "children"),
    Output("pf-tx-buy", "style"),
    Output("pf-tx-sell", "style"),
    Output("pf-tx-unit-sh", "style"),
    Output("pf-tx-unit-usd", "style"),
    Output("pf-tx-qty-pre", "children"),
    Output("pf-tx-qty-post", "children"),
    Output("pf-tx-all", "style"),
    Output("pf-tx-preview", "children"),
    Output("pf-tx-hint", "children"),
    Output("pf-tx-cash", "options"),
    Output("pf-tx-cash", "style"),
    Output("pf-tx-save", "children"),
    Output("pf-tx-save", "disabled"),
    Input("pf-tx-kind", "data"),
    Input("pf-tx-unit", "data"),
    Input("pf-tx-qty", "value"),
    Input("pf-tx-price", "value"),
    Input("pf-tx-cash", "value"),
    Input("pf-tx-ctx", "data"),
)


app.clientside_callback(
    """
    function() { return {display: "none"}; }
    """,
    Output("pf-tx-modal", "style", allow_duplicate=True),
    Input("pf-tx-cancel", "n_clicks"),
    Input("pf-tx-close", "n_clicks"),
    Input("pf-tx-backdrop", "n_clicks"),
    prevent_initial_call=True,
)


# Holdings tabs: Open / Closed / Transactions.
app.clientside_callback(
    """
    function() {
        const trig = window.dash_clientside.callback_context.triggered_id || "pf-tab-open";
        const key = trig.replace("pf-tab-", "");
        const on = %s, off = %s, keys = ["open", "closed", "all", "div"];
        return [key].concat(keys.map(function (k) { return k === key ? on : off; }))
            .concat(keys.map(function (k) { return k === key ? {overflowX: "auto"} : {display: "none"}; }));
    }
    """ % (json.dumps(_pf_tab_style(True)), json.dumps(_pf_tab_style(False))),
    Output("pf-tab", "data"),
    *[Output(f"pf-tab-{k}", "style") for k in ("open", "closed", "all", "div")],
    *[Output(f"pf-tabpanel-{k}", "style") for k in ("open", "closed", "all", "div")],
    *[Input(f"pf-tab-{k}", "n_clicks") for k in ("open", "closed", "all", "div")],
    prevent_initial_call=True,
)


# A row's chevron toggles its transactions; pf-expanded remembers which are
# open so a re-render (every edit, the 5-minute refresh) keeps them open.
app.clientside_callback(
    """
    function(_clicks, expanded) {
        const cc = window.dash_clientside.callback_context;
        const hit = (cc.triggered || []).find(function (t) { return t.value; });
        if (!hit) { return window.dash_clientside.no_update; }
        const id = JSON.parse(hit.prop_id.slice(0, hit.prop_id.lastIndexOf(".")));
        const key = id.t + "|" + id.v, list = (expanded || []).slice(), i = list.indexOf(key);
        if (i >= 0) { list.splice(i, 1); } else { list.push(key); }
        return list;
    }
    """,
    Output("pf-expanded", "data"),
    Input({"type": "pf-expand", "t": ALL, "v": ALL}, "n_clicks"),
    State("pf-expanded", "data"),
    prevent_initial_call=True,
)

app.clientside_callback(
    """
    function(expanded, _open, _closed, styles, classes) {
        // Only rows whose state changed: the Open table already arrives
        // drawn as it was (render_portfolio), and every prop set costs a
        // pass over the whole page in Dash's renderer.
        const cc = window.dash_clientside.callback_context, nu = window.dash_clientside.no_update;
        const open = new Set(expanded || []);
        const isOpen = function (o) { return open.has(o.id.t + "|" + o.id.v); };
        let changed = false;
        const st = cc.outputs_list[0].map(function (o, i) {
            const want = isOpen(o) ? "block" : "none";
            if (((styles || [])[i] || {}).display === want) { return nu; }
            changed = true;
            return {display: want};
        });
        const cl = cc.outputs_list[1].map(function (o, i) {
            const want = "pf-chev" + (isOpen(o) ? " open" : "");
            if ((classes || [])[i] === want) { return nu; }
            changed = true;
            return want;
        });
        if (!changed) { throw window.dash_clientside.PreventUpdate; }
        return [st, cl];
    }
    """,
    Output({"type": "pf-detail", "t": ALL, "v": ALL}, "style"),
    Output({"type": "pf-expand", "t": ALL, "v": ALL}, "className"),
    Input("pf-expanded", "data"),
    Input("pf-open-rows", "children"),
    Input("pf-closed-rows", "children"),
    State({"type": "pf-detail", "t": ALL, "v": ALL}, "style"),
    State({"type": "pf-expand", "t": ALL, "v": ALL}, "className"),
)


# Holdings carried over from before transactions existed: swap an entry
# price that was a dividend-adjusted close for the real one (see
# portfolio.fix_adjusted_entries), once, when the portfolio is first opened.
@app.callback(
    Output("portfolios-store", "data", allow_duplicate=True),
    Input("portfolio-panel", "style"),
    Input("active-portfolio", "data"),
    State("portfolios-store", "data"),
    prevent_initial_call=True,
)
def fix_carried_over_prices(panel_style, active_id, local):
    if not _pf_panel_open(panel_style):
        raise PreventUpdate
    shown = _pf_find(accounts.clean_portfolios(local), active_id)
    if shown is None or not any(tx.get("chk") for h in shown["holdings"] for tx in h["tx"]):
        raise PreventUpdate
    portfolios = _portfolios_base(local)
    p = _pf_find(portfolios, active_id)
    if p is None or not portfolio_data.fix_adjusted_entries(p):
        raise PreventUpdate
    return _commit_portfolios(portfolios)


_rss_at_ready = _rss_mb()
print(f"Worker ready: dash_app imported in {time.perf_counter() - _IMPORT_STARTED:.1f}s"
      f" | rss: {f'{_rss_at_ready:.0f}MB' if _rss_at_ready else 'n/a'}", flush=True)

if __name__ == "__main__":
    # threaded=True matters here specifically: building the cross-chamber
    # activity summary (see congress_trades.build_activity_summary) is a
    # one-time ~1-2 minute call, and without threading it would block the
    # single-threaded dev server -- freezing every other tab/user -- for
    # that whole window instead of just showing a loading state on the
    # two tables that need it.
    app.run(debug=True, threaded=True)
