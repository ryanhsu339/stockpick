"""Last-30-days news and social digest for a stock ticker.

Wraps the research engine from https://github.com/mvanhorn/last30days-skill
(MIT). For a ticker it searches Google/Bing News, StockTwits, Polymarket,
Hacker News and Reddit, and returns a compact digest: news articles,
prediction-market odds, Hacker News discussions, StockTwits posts and the
StockTwits bullish/bearish tally, each item linked to its original. No API
keys are needed.

Setup (scripts/build_social_engine.sh does both on Render):
- The engine is fetched once, at a pinned commit, into vendor/last30days
  (git-ignored). Set LAST30DAYS_ENGINE_DIR to use a copy somewhere else.
- News needs the news-rss-pp-cli binary, looked for in ./bin, then $GOBIN
  or ~/go/bin. Without it the digest just has no news.

Command line:
    python social_brief.py NVDA              # markdown brief
    python social_brief.py NVDA --json       # the digest
    python social_brief.py NVDA --raw        # the engine's full JSON

In the app (dash_app.py), call lookup(ticker) from a callback: it answers
from the cache or starts a background run, and never blocks for the ~17s a
run takes.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_log = logging.getLogger(__name__)

ENGINE_REPO = "https://github.com/mvanhorn/last30days-skill.git"
ENGINE_COMMIT = "3c8e96b510eff2d42de2b87468ea3210670a10b9"  # v4.10.0, reviewed 2026-12-12

_ROOT = Path(__file__).resolve().parent
_ENGINE_DIR = Path(os.environ.get("LAST30DAYS_ENGINE_DIR") or _ROOT / "vendor" / "last30days")
_ENGINE_SCRIPT = _ENGINE_DIR / "skills" / "last30days" / "scripts" / "last30days.py"
_TICKER_MAP_PATH = _ROOT / "data" / "ticker_map.json"

# Sources that matter for a stock and need no key or login.
SOURCES = "news_rss,stocktwits,polymarket,hackernews,reddit"

_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9]{0,5}([.\-][A-Z0-9]{1,2})?$")
_COMPANY_SUFFIX_RE = re.compile(
    r"[\s,]+(inc|corp|corporation|co|company|ltd|limited|plc|holdings?|group|"
    r"sa|nv|ag|se|lp|llc)\.?$",
    re.IGNORECASE,
)
_CASHTAGS_ONLY_RE = re.compile(r"^[\s\W]*(\$[A-Za-z][A-Za-z0-9.]*[\s\W]*)+$")
# Quote/option-chain pages that news feeds list as articles, e.g.
# "VOO 261211 545.00P (VOO261211P545000) Stock Options Chain | Quotes & News".
_NOT_NEWS_RE = re.compile(r"\b\d{6}[CP]\d|options chain|\| quotes? & news|stock price.{0,40}stock quote", re.IGNORECASE)


# --- Engine -----------------------------------------------------------------

def normalize_ticker(ticker: str) -> str | None:
    t = (ticker or "").strip().upper().lstrip("$")
    return t if _TICKER_RE.match(t) else None


def company_name(ticker: str) -> str | None:
    """Short company name from the SEC ticker map, e.g. 'MICROSOFT CORP' -> 'Microsoft'."""
    try:
        rows = json.loads(_TICKER_MAP_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    sec_ticker = ticker.replace(".", "-")
    title = next((r["title"] for r in rows if r.get("ticker") == sec_ticker), None)
    if not title:
        return None
    name = re.sub(r"\s*/[A-Z]{2,}/?$", "", title.strip())  # "/DE/" state tags
    for _ in range(3):  # "Holdings Group Inc."
        name = _COMPANY_SUFFIX_RE.sub("", name).strip(" ,.&")
    if name.isupper():
        name = name.title()
    return name or None


def _plan(ticker: str, company: str) -> dict:
    """Query plan for the engine (its runbook's Step 0.75 format).

    Without one the engine's fallback planner searches every source for the
    topic string, which for news means an odd exact-phrase query.
    """
    name = company or ticker
    label = f"{company} ({ticker})" if company else ticker
    subqueries = [{
        "label": "primary",
        "search_query": f"{name} stock",
        "ranking_query": f"What moved {label} stock in the last 30 days, and how are investors reacting?",
        "sources": ["news_rss", "stocktwits", "hackernews", "reddit", "polymarket"],
        "weight": 1.0,
    }]
    if company:
        subqueries.append({
            "label": "company",
            "search_query": company,
            "ranking_query": f"What notable business news about {company} happened recently?",
            "sources": ["news_rss", "hackernews", "reddit"],
            "weight": 0.8,
        })
    return {
        "intent": "breaking_news",
        "freshness_mode": "strict_recent",
        "cluster_mode": "story",
        "subqueries": subqueries,
        "polymarket_hints": {"kind": "company", "aliases": [a for a in (company, ticker) if a]},
    }


def _child_path() -> str:
    """PATH for the engine, with the folders news-rss-pp-cli may be in on it.

    Install the tool locally with:
      go install github.com/mvanhorn/printing-press-library/library/media-and-entertainment/news-rss/cmd/news-rss-pp-cli@c511d152aa07135f3cbf100e9da6e2c7d1dc9ede
    """
    path = os.environ.get("PATH", "")
    go_bin = Path(os.environ.get("GOBIN") or Path(os.environ.get("GOPATH") or Path.home() / "go") / "bin")
    for d in (go_bin, _ROOT / "bin"):  # ./bin ends up first
        if d.is_dir() and str(d).lower() not in path.lower():
            path = os.pathsep.join([str(d), path])
    return path


def ensure_engine() -> Path:
    """Fetch the engine at the pinned commit if it isn't there yet."""
    if _ENGINE_SCRIPT.is_file():
        return _ENGINE_SCRIPT
    if "LAST30DAYS_ENGINE_DIR" in os.environ:
        raise FileNotFoundError(f"No engine at {_ENGINE_SCRIPT}")
    _ENGINE_DIR.mkdir(parents=True, exist_ok=True)
    git = ["git", "-C", str(_ENGINE_DIR)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "fetch", "-q", "--depth", "1", ENGINE_REPO, ENGINE_COMMIT], check=True)
    subprocess.run([*git, "checkout", "-q", "FETCH_HEAD"], check=True)
    return _ENGINE_SCRIPT


def get_results(ticker: str, company: str | None = None, days: int = 30, timeout: float = 180) -> dict:
    """Run the engine for ``ticker`` and return its raw JSON report.

    ``items_by_source`` maps each source to its items, each with ``title``,
    ``url``, ``published_at``, ``snippet``, ``body``, ``engagement``,
    ``metadata`` and ``local_rank_score``. (The engine's own top-results list
    keeps only a few items per run, so the digest is built from these.)
    """
    t = normalize_ticker(ticker)
    if not t:
        raise ValueError(f"Not a ticker: {ticker!r}")
    company = (company or company_name(t) or "").strip()
    script = ensure_engine()

    # A cashtag in the topic is what switches the StockTwits source on.
    topic = f"${t} {company} stock" if company else f"${t} stock"
    cmd = [
        sys.executable, str(script), topic,
        "--research-only",
        "--search", SOURCES,
        "--days", str(days),
        "--emit", "json",
        "--json-profile", "raw",
        "--no-browser-cookies",
        "--auto-resolve",
        "--plan", "-",
    ]
    if company:
        cmd += ["--ticker", f"{t}:{company}"]

    env = dict(os.environ)
    # Under Claude Code the engine refuses to plan for itself; let it.
    env.pop("CLAUDECODE", None)
    env.update(
        LAST30DAYS_ALLOW_ENGINE_PLAN="1",
        LAST30DAYS_ENGINE="python",  # no native-binary download at run time
        LAST30DAYS_LIBRARY_CONTEXT="off",  # don't mix in earlier runs
        LAST30DAYS_AUTO_CAPTURE="off",
        EXCLUDE_SOURCES="jobs",  # the engine adds a careers-page source for companies
        PYTHONIOENCODING="utf-8",
        PATH=_child_path(),
    )
    proc = subprocess.run(
        cmd,
        input=json.dumps(_plan(t, company)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
    )
    try:
        report = json.loads(proc.stdout)
    except ValueError:
        report = None
    if proc.returncode != 0 or not isinstance(report, dict):
        tail = "\n".join(proc.stderr.strip().splitlines()[-15:])
        raise RuntimeError(f"last30days engine failed (exit {proc.returncode}):\n{tail}")
    report["ticker"], report["company"] = t, company
    return report


# --- Digest -----------------------------------------------------------------

def _clean(text) -> str:
    return " ".join(html.unescape(str(text or "")).split())


def _url(url) -> str:
    """The URL if it's plain http(s), else "" (the text is from the internet)."""
    url = str(url or "").strip()
    return url if re.match(r"^https?://[^\s\"'<>]+$", url, re.IGNORECASE) else ""


def _num(value) -> int:
    return int(value) if isinstance(value, (int, float)) and value > 0 else 0


def _ranked(report: dict, source: str) -> list[dict]:
    items = (report.get("items_by_source") or {}).get(source) or []
    return sorted(items, key=lambda i: -(i.get("local_rank_score") or 0))


def _dedupe(items: list[dict], key: str, limit: int) -> list[dict]:
    out, seen = [], set()
    for item in items:
        k = item[key].lower()[:80]
        if k and k not in seen:
            seen.add(k)
            out.append(item)
        if len(out) >= limit:
            break
    return out


def digest_from_report(report: dict, limit: int = 10) -> dict:
    """The compact digest the app caches and renders (~10KB)."""
    news = []
    for i in _ranked(report, "news_rss"):
        title, url = _clean(i.get("title")), _url(i.get("url"))
        if title and url and not _NOT_NEWS_RE.search(title):
            body = _clean(i.get("body")) or _clean(i.get("snippet"))
            news.append({
                "title": title, "url": url,
                "publisher": _clean(i.get("container") or i.get("author")),
                "date": str(i.get("published_at") or "")[:10],
                "snippet": "" if body == title else body[:300],
            })

    markets = []
    for i in _ranked(report, "polymarket"):
        head = (i.get("metadata") or {}).get("headline") or {}
        price, url = head.get("price"), _url(i.get("url"))
        if url and head.get("question") and isinstance(price, (int, float)) and 0 <= price <= 1:
            markets.append({
                "title": _clean(i.get("title")), "url": url,
                "question": _clean(head["question"]), "odds": float(price),
                "move": _clean(i.get("snippet")),
            })

    discussions = []
    for source in ("hackernews", "reddit"):
        for i in _ranked(report, source):
            title, url = _clean(i.get("title")), _url(i.get("url"))
            if not (title and url):
                continue
            eng = i.get("engagement") or {}
            meta = i.get("metadata") or {}
            thread = _url(meta.get("hn_url")) if source == "hackernews" else url
            discussions.append({
                "source": "Hacker News" if source == "hackernews" else "Reddit",
                "title": title, "url": url, "thread_url": thread or url,
                "date": str(i.get("published_at") or "")[:10],
                "points": _num(eng.get("points") or eng.get("score")),
                "comments": _num(eng.get("comments") or eng.get("num_comments")),
            })

    posts, sentiment = [], None
    for i in _ranked(report, "stocktwits"):
        meta = i.get("metadata") or {}
        agg = meta.get("sentiment_aggregate")
        if sentiment is None and isinstance(agg, dict) and _num(agg.get("sample")):
            sentiment = {k: _num(agg.get(k)) for k in ("bullish", "bearish", "untagged", "sample")}
        text, url = _clean(i.get("body")) or _clean(i.get("title")), _url(i.get("url"))
        if not url or not text or _CASHTAGS_ONLY_RE.match(text):  # bare "$NVDA" posts
            continue
        posts.append({
            "text": text[:400], "url": url, "author": _clean(i.get("author")),
            "date": str(i.get("published_at") or "")[:10],
            "sentiment": meta.get("sentiment") if meta.get("sentiment") in ("Bullish", "Bearish") else "",
            "likes": _num((i.get("engagement") or {}).get("likes")),
        })

    status = {}
    for source, s in (report.get("source_status") or {}).items():
        if source in SOURCES.split(","):
            status[source] = s.get("state") if isinstance(s, dict) else str(s)

    return {
        "ticker": report.get("ticker", ""),
        "company": report.get("company", ""),
        "fetched_at": time.time(),
        "range_from": str(report.get("range_from") or ""),
        "range_to": str(report.get("range_to") or ""),
        "news": _dedupe(news, "title", limit),
        "markets": _dedupe(markets, "title", limit),
        "discussions": _dedupe(discussions, "title", limit),
        "posts": _dedupe(posts, "text", limit),
        "sentiment": sentiment,
        "status": status,
    }


def get_digest(ticker: str, company: str | None = None, days: int = 30, limit: int = 10) -> dict:
    return digest_from_report(get_results(ticker, company=company, days=days), limit=limit)


def is_empty(digest: dict | None) -> bool:
    return not digest or not any(digest.get(k) for k in ("news", "markets", "discussions", "posts", "sentiment"))


# --- Markdown (command line) ------------------------------------------------

def _short(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 3].rstrip() + "..."


def render_brief(digest: dict, limit: int = 8) -> str:
    """Markdown brief, one section per source, each item linked to its original."""
    company = digest.get("company")
    lines = [
        f"# {digest.get('ticker')} news & social brief" + (f" ({company})" if company else ""),
        "",
        f"{digest.get('range_from')} to {digest.get('range_to')}. Social posts are unverified "
        "user content; check claims against the news.",
        "",
    ]
    s = digest.get("sentiment")
    if s and (s["bullish"] + s["bearish"]):
        pct = round(100 * s["bullish"] / (s["bullish"] + s["bearish"]))
        lines += [f"**StockTwits sentiment:** {pct}% bullish of tagged posts ({s['bullish']} bullish, "
                  f"{s['bearish']} bearish, {s['untagged']} untagged; last {s['sample']} messages)", ""]
    sections = [
        ("News", digest.get("news"), lambda i: [
            f"- [{_short(i['title'], 140)}]({i['url']})",
            "  _" + " · ".join(x for x in (i["publisher"], i["date"]) if x) + "_",
            *([f"  > {_short(i['snippet'], 300)}"] if i["snippet"] else [])]),
        ("Prediction markets (Polymarket)", digest.get("markets"), lambda i: [
            f"- [{i['title']}]({i['url']})",
            f"  {i['question']} **{i['odds'] * 100:.0f}%**" + (f" · {i['move']}" if i["move"] else "")]),
        ("Discussions", digest.get("discussions"), lambda i: [
            f"- [{_short(i['title'], 140)}]({i['url']})",
            "  _" + " · ".join(x for x in (
                i["source"], i["date"],
                f"{i['points']:,} points" if i["points"] else "",
                f"{i['comments']:,} comments" if i["comments"] else "",
                f"[thread]({i['thread_url']})" if i["thread_url"] != i["url"] else "") if x) + "_"]),
        ("StockTwits posts", digest.get("posts"), lambda i: [
            f"- [{_short(i['text'], 220)}]({i['url']})",
            "  _" + " · ".join(x for x in (
                f"@{i['author']}" if i["author"] else "", i["date"], i["sentiment"],
                f"{i['likes']} likes" if i["likes"] else "") if x) + "_"]),
    ]
    for heading, items, fmt in sections:
        if items:
            lines += [f"## {heading}", ""]
            for item in items[:limit]:
                lines += fmt(item)
            lines.append("")
    status = digest.get("status") or {}
    if status:
        lines.append("Sources: " + ", ".join(f"{k} {v}" for k, v in status.items()))
    return "\n".join(lines).strip()


def get_brief(ticker: str, company: str | None = None, days: int = 30, limit: int = 8) -> str:
    return render_brief(get_digest(ticker, company=company, days=days), limit=limit)


# --- Cache and background runs (for the app) --------------------------------

FRESH_SECONDS = 3 * 3600       # served without a refresh
NO_NEWS_FRESH_SECONDS = 15 * 60  # same, for a digest without news (often a fetch problem)
MAX_AGE_SECONDS = 24 * 3600    # served (while refreshing) up to this old
RETRY_AFTER_SECONDS = 10 * 60  # after a failed run
_MAX_WORKERS = 2               # ~80MB each; Render's instance has 512MB
_MAX_PENDING = 8               # beyond this, callers just poll again later
_MEMORY_ITEMS = 200            # ~10KB each


def _cache_dir() -> Path:
    if os.environ.get("SOCIAL_CACHE_DIR"):
        return Path(os.environ["SOCIAL_CACHE_DIR"])
    if os.environ.get("USER_DB_PATH"):  # Render's persistent disk
        return Path(os.environ["USER_DB_PATH"]).parent / "social_briefs"
    return _ROOT / ".cache" / "social_briefs"


def enabled() -> bool:
    return os.environ.get("SOCIAL_NEWS_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


_lock = threading.Lock()
_executor: ThreadPoolExecutor | None = None
_pending: set[str] = set()
_failures: dict[str, float] = {}
_memory: OrderedDict[str, dict] = OrderedDict()


def _reset_after_fork() -> None:
    """gunicorn forks the worker from a master that imported the app; a lock
    or pool inherited mid-use would be stuck forever in the child."""
    global _lock, _executor
    _lock = threading.Lock()
    _executor = None
    _pending.clear()


if hasattr(os, "register_at_fork"):  # POSIX only; Windows never forks
    os.register_at_fork(after_in_child=_reset_after_fork)


def _read_disk(t: str) -> dict | None:
    try:
        return json.loads((_cache_dir() / f"{t}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_disk(t: str, digest: dict) -> None:
    d = _cache_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f"{t}.json.tmp"
        tmp.write_text(json.dumps(digest), encoding="utf-8")
        tmp.replace(d / f"{t}.json")
    except OSError as e:
        _log.warning("social_brief: can't write cache for %s: %s", t, e)


def _remember(t: str, digest: dict) -> None:
    _memory[t] = digest
    _memory.move_to_end(t)
    while len(_memory) > _MEMORY_ITEMS:
        _memory.popitem(last=False)


_tool_checked = False


def _log_news_tool_once() -> None:
    """Say once per process whether news-rss-pp-cli is findable -- without
    it the card silently has no headlines."""
    global _tool_checked
    if _tool_checked:
        return
    _tool_checked = True
    found = shutil.which("news-rss-pp-cli", path=_child_path())
    if found:
        _log.warning("social_brief: news tool found at %s", found)
    else:
        _log.warning("social_brief: news-rss-pp-cli not found (looked in ./bin, $GOBIN, ~/go/bin "
                     "and PATH); the News card will have no headlines")


def _log_missing_news(t: str, report: dict) -> None:
    status = (report.get("source_status") or {}).get("news_rss")
    state = status.get("state") if isinstance(status, dict) else status
    error = (report.get("errors_by_source") or {}).get("news_rss", "")
    _log.warning("social_brief: no news for %s (news_rss state=%s; %s)", t, state, str(error)[:300])


def _run(t: str) -> None:
    try:
        _log_news_tool_once()
        report = get_results(t)
        digest = digest_from_report(report)
        if not digest["news"]:
            _log_missing_news(t, report)
        _write_disk(t, digest)
        with _lock:
            _remember(t, digest)
            _failures.pop(t, None)
    except Exception as e:  # noqa: BLE001 -- any failure just hides the card
        _log.warning("social_brief: run for %s failed: %s", t, e)
        with _lock:
            _failures[t] = time.time()
    finally:
        with _lock:
            _pending.discard(t)


def lookup(ticker: str) -> tuple[str, dict | None]:
    """Cached digest for ``ticker``, starting a background run when it's
    missing or old. Returns (state, digest):

    - ("ready", digest): show it (it may be up to a day old while a fresh
      run is under way).
    - ("pending", None): a run is under way; ask again in a few seconds.
    - ("error", None): the last run failed recently; nothing to show.
    - ("disabled", None): SOCIAL_NEWS_ENABLED is off.
    """
    global _executor
    if not enabled():
        return "disabled", None
    t = normalize_ticker(ticker)
    if not t:
        return "error", None
    now = time.time()
    with _lock:
        digest = _memory.get(t)
    if digest is None:
        digest = _read_disk(t)
    age = now - digest.get("fetched_at", 0) if digest else None
    with _lock:
        if digest is not None:
            _remember(t, digest)
        fresh_for = FRESH_SECONDS if digest and digest.get("news") else NO_NEWS_FRESH_SECONDS
        if age is not None and age < fresh_for:
            return "ready", digest
        usable = age is not None and age < MAX_AGE_SECONDS
        failed_at = _failures.get(t)
        if failed_at and now - failed_at < RETRY_AFTER_SECONDS:
            return ("ready", digest) if usable else ("error", None)
        if t not in _pending and len(_pending) < _MAX_PENDING:
            if _executor is None:
                _executor = ThreadPoolExecutor(max_workers=_MAX_WORKERS, thread_name_prefix="social-brief")
            _pending.add(t)
            _executor.submit(_run, t)
        return ("ready", digest) if usable else ("pending", None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("ticker")
    parser.add_argument("--company", help="Company name (default: from data/ticker_map.json)")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--limit", type=int, default=8, help="Most items per section")
    out = parser.add_mutually_exclusive_group()
    out.add_argument("--json", action="store_true", help="Print the digest as JSON")
    out.add_argument("--raw", action="store_true", help="Print the engine's full JSON report")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if args.raw:
        print(json.dumps(get_results(args.ticker, company=args.company, days=args.days), indent=2))
    elif args.json:
        print(json.dumps(get_digest(args.ticker, company=args.company, days=args.days), indent=2))
    else:
        print(get_brief(args.ticker, company=args.company, days=args.days, limit=args.limit))


if __name__ == "__main__":
    main()
