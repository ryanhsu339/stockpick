"""What focused stock-picking funds did last quarter, taken together: the
stocks several of them bought, sold, opened or dropped. Shown under the Top
Buys cards on the Managers tab.

build_top_managers.py computes it weekly into thirteenf_top_buys.json (key
"smart_money"). To recompute only this from the committed top-managers
snapshot (which lacks the smaller funds in FOCUSED_FUNDS), without calling
the SEC: python smart_money.py
"""

import json
import re
from collections import Counter, defaultdict

from company_growth_calc import resolve_ticker_for_security
from thirteenf import (_NON_HEADLINE_SECURITY_RE, _TOP_BUYS_PATH, _company_word, _prev_equity_total_m,
                       _reissued_cusips, iter_top_managers_snapshot)

# Funds that pick stocks and hold meaningful positions in them. Left out on
# purpose: index funds, banks, brokers, market makers, quant and multi-manager
# funds (Citadel, Millennium, Renaissance, ...), whose trades say little about
# conviction. All but the last group are also in thirteenf.NOTABLE_FUND_CIKS,
# so the weekly job always builds them whatever their size.
FOCUSED_FUNDS = {
    1067983: "Berkshire Hathaway", 2026053: "Pershing Square", 1167483: "Tiger Global", 1135730: "Coatue",
    1103804: "Viking Global", 1747057: "D1 Capital", 1061165: "Lone Pine", 1040273: "Third Point",
    1791786: "Elliott", 1656456: "Appaloosa", 921669: "Icahn", 1029160: "Soros Fund Management",
    1536411: "Duquesne Family Office", 1061768: "Baupost", 1489933: "Greenlight (DME Capital)",
    1709323: "Himalaya Capital", 1649339: "Scion Asset Management", 1549575: "Dalal Street (Pabrai)",
    1647251: "TCI Fund Management", 2045724: "Situational Awareness", 1697748: "ARK Investment Management",
    1569205: "Fundsmith", 1387322: "Whale Rock", 934639: "Maverick", 1541617: "Altimeter",
    1798849: "Durable Capital", 1602189: "Dragoneer", 1517137: "Starboard Value", 1345471: "Trian",
    1418814: "ValueAct", 1582090: "Sachem Head", 1138995: "Glenview Capital", 1112520: "Akre Capital",
    1720792: "Ruane, Cunniff & Goldfarb", 860643: "Gardner Russo & Quinn", 1358706: "Abrams Capital",
    1581811: "Egerton Capital", 909661: "Farallon", 1020066: "Sands Capital", 1608485: "Lansdowne Partners",
    1113000: "Kensico Capital", 905567: "Yacktman",
    # Large enough for the weekly job's pool of the 1,000 biggest filers.
    1517857: "Soroban Capital", 1508097: "Sanders Capital", 1509842: "PointState Capital",
    945631: "Eagle Capital", 1963565: "Value Aligned Research", 900973: "Winslow Capital",
    1230239: "Alkeon Capital", 1687241: "Castle Hook", 1700574: "Holocene Advisors",
    1663865: "Orbis Allan Gray", 948669: "Parnassus", 1027796: "Pzena", 813917: "Harris Associates (Oakmark)",
    1697233: "GQG Partners", 200217: "Dodge & Cox", 1088875: "Baillie Gifford", 1061186: "WCM",
    763212: "PRIMECAP", 1466153: "Artisan Partners", 1017918: "Baron (BAMCO)", 1325447: "First Eagle",
    53417: "Jennison", 937729: "Fayez Sarofim", 1164833: "Hotchkis & Wiley",
}
MIN_WEIGHT_PCT = 1.0   # of the fund's equity: after a buy, before a sale
MIN_CHANGE_PCT = 10.0  # change in shares; smaller moves are often just cash flows
# Leftover shares don't make a position: a stake grown from under this weight
# counts as opened, and one cut by at least DROPPED_PCT as dropped.
OPENED_FROM_PCT = 0.1
DROPPED_PCT = 90.0
MIN_FUNDS = 2          # one fund alone isn't a pattern
TOP_N = 10
MAX_SPELLINGS = 12


def _fund_moves(comparison, skip_cusips):
    """{company: move} for one fund's meaningful moves. A company is the
    CUSIP's first 6 characters, so share classes (GOOG / GOOGL) count once."""
    rows = {}
    # A capped snapshot drops exits (weight 0 sorts last) from all_positions,
    # but the biggest are still in top_decreases.
    for key in ("all_positions", "top_increases", "top_decreases"):
        for r in comparison.get(key) or ():
            rows.setdefault(r["cusip"], r)
    prev_total_m = _prev_equity_total_m(comparison)
    companies = defaultdict(lambda: {"now": 0.0, "before": 0.0, "weight": 0.0, "prev_weight": 0.0,
                                     "held": False, "prev_held": False, "issuer": "", "size": -1.0})
    for cusip, r in rows.items():
        if cusip in skip_cusips or _NON_HEADLINE_SECURITY_RE.search(r["issuer"]):
            continue
        c = companies[cusip[:6]]
        shares, prev_shares = r.get("shares_m") or 0, r.get("prev_shares_m") or 0
        # The move rows carry no price or previous weight, only the change's value.
        price = (r.get("share_price") or r.get("prev_share_price")
                 or (abs((r.get("delta_shares_value_m") or 0) / (shares - prev_shares)) if shares != prev_shares else 0))
        prev_weight = r.get("prev_portfolio_pct")
        if prev_weight is None:
            prev_weight = prev_shares * price / prev_total_m * 100 if prev_total_m else 0
        # Both quarters' shares at one price, so the change is in shares, not price.
        c["now"] += shares * price
        c["before"] += prev_shares * price
        c["weight"] += r.get("portfolio_pct") or 0
        c["prev_weight"] += prev_weight
        c["held"] |= bool(shares)
        c["prev_held"] |= bool(prev_shares)
        size = max(shares, prev_shares) * price
        if size > c["size"]:
            c["size"], c["issuer"], c["cusip"] = size, " ".join(r["issuer"].split()), cusip
    # The fund's own stock, and a company both opened and exited under
    # different CUSIPs (a conversion or redomicile), aren't trades.
    opened = {_company_word(c["issuer"]) for c in companies.values() if c["held"] and not c["prev_held"]}
    exited = {_company_word(c["issuer"]) for c in companies.values() if c["prev_held"] and not c["held"]}
    skip_words = ({_company_word(comparison.get("manager_name") or "")} | (opened & exited)) - {None}

    moves = {}
    for key, c in companies.items():
        if _company_word(c["issuer"]) in skip_words:
            continue
        if c["held"] and not c["prev_held"]:
            kind, change = "new", None
        elif c["prev_held"] and not c["held"]:
            kind, change = "exited", -100.0
        else:
            if not c["before"]:
                continue
            change = (c["now"] / c["before"] - 1) * 100
            if abs(change) < MIN_CHANGE_PCT:
                continue
            kind = "added" if change > 0 else "trimmed"
        if (c["weight"] if kind in ("new", "added") else c["prev_weight"]) < MIN_WEIGHT_PCT:
            continue
        moves[key] = {"kind": kind, "change_pct": None if change is None else round(change, 1),
                      "weight": round(c["weight"], 2), "prev_weight": round(c["prev_weight"], 2),
                      "issuer": c["issuer"], "cusip": c["cusip"], "size": c["size"]}
    return moves


# "META PLATFORMS INC (CL A)", "ALPHABET INC-C" -> the bare company name,
# which the ticker resolver matches when the share-class text defeats it.
SHARE_CLASS_SUFFIX_RE = re.compile(r"\s*\(.*?\)\s*$|-[A-Z]$")


def resolve_row(row, companies):
    """(ticker or None, readable company name, issuer as filed) for one of
    smart_money_moves' rows, from the commonest spelling that matches."""
    def bare(name):
        return SHARE_CLASS_SUFFIX_RE.sub("", name).strip() or name

    issuer, ticker = row["issuer"], None
    for name in [*(row.get("names") or []), row["issuer"]]:
        ticker = resolve_ticker_for_security(name, companies) or resolve_ticker_for_security(bare(name), companies)
        if ticker:
            issuer = name
            break
    company = bare(issuer)
    if company.isupper():
        company = re.sub(r"'S\b", "'s", company.title())  # title() gives "Dick'S"
    return ticker, company, issuer


def _add_spellings(rows, comparisons):
    """Give each row "names": the issuer spellings most filers use, commonest
    first. Some filers cut names short ("TAIWAN SEMICONDUCTOR MANUFAC"),
    which then match no ticker."""
    wanted = {row["cusip"] for row in rows}
    names = defaultdict(Counter)
    for comparison in comparisons.values():
        for r in comparison.get("all_positions") or ():
            if r["cusip"] in wanted:
                names[r["cusip"]][" ".join(r["issuer"].split())] += 1
    for row in rows:
        row["names"] = [name for name, _n in names[row["cusip"]].most_common(MAX_SPELLINGS)]


def smart_money_moves(comparisons, top_n=TOP_N):
    """{"period", "previous_period", "fund_count", "bought", "sold",
    "opened", "dropped"} from {cik: split-adjusted comparison}. The lists hold
    {"issuer", "cusip", "names", "moves": [each fund's move]}; bought and sold rank by
    funds on that side minus funds on the other. Only funds on the quarter
    most of them have reported are counted, so quarters are never mixed."""
    by_cik = {int(cik): c for cik, c in comparisons.items()}
    focused = {cik: by_cik[cik] for cik in FOCUSED_FUNDS if cik in by_cik}
    periods = Counter((c.get("latest_period"), c.get("previous_period")) for c in focused.values())
    if not periods:
        return {}
    period = max(periods, key=lambda p: (periods[p], p[0] or ""))
    focused = {cik: c for cik, c in focused.items() if (c.get("latest_period"), c.get("previous_period")) == period}
    skip_cusips = _reissued_cusips(comparisons)
    companies = {}
    for cik, comparison in focused.items():
        for key, m in _fund_moves(comparison, skip_cusips).items():
            c = companies.setdefault(key, {"moves": [], "size": -1.0})
            if m["size"] > c["size"]:
                c["size"], c["issuer"], c["cusip"] = m["size"], m["issuer"], m["cusip"]
            c["moves"].append({"cik": cik, "fund": FOCUSED_FUNDS[cik],
                               **{k: m[k] for k in ("kind", "change_pct", "weight", "prev_weight")}})

    def ranked(is_on, is_off=lambda m: False):
        found = []
        for c in companies.values():
            on = [m for m in c["moves"] if is_on(m)]
            off = [m for m in c["moves"] if is_off(m)]
            if len(on) < MIN_FUNDS or len(on) <= len(off):
                continue
            weight = sum(max(m["weight"], m["prev_weight"]) for m in on)
            # Funds on this side first, the largest positions first within each side.
            moves = [m for side in (on, off)
                     for m in sorted(side, key=lambda m: -max(m["weight"], m["prev_weight"]))]
            found.append(((len(on) - len(off), len(on), weight),
                          {"issuer": c["issuer"], "cusip": c["cusip"], "moves": moves}))
        found.sort(key=lambda f: f[0], reverse=True)
        return [row for _rank, row in found[:top_n]]

    def bought(m):
        return m["kind"] in ("new", "added")

    def sold(m):
        return not bought(m)

    def opened(m):
        return bought(m) and m["prev_weight"] < OPENED_FROM_PCT

    def dropped(m):
        return sold(m) and m["change_pct"] <= -DROPPED_PCT

    lists = {"bought": ranked(bought, sold), "sold": ranked(sold, bought),
             "opened": ranked(opened), "dropped": ranked(dropped)}
    _add_spellings([row for rows in lists.values() for row in rows], comparisons)
    return {"period": period[0], "previous_period": period[1],
            "fund_count": len(focused), **lists}


def main():
    top_buys = json.loads(_TOP_BUYS_PATH.read_text(encoding="utf-8"))
    result = smart_money_moves(dict(iter_top_managers_snapshot()))
    top_buys["smart_money"] = result
    _TOP_BUYS_PATH.write_text(json.dumps(top_buys, indent=1), encoding="utf-8")
    print(f"{result['period']}: {result['fund_count']} funds")
    for key in ("bought", "sold", "opened", "dropped"):
        print(f"\n{key}")
        for row in result[key]:
            print(f"  {row['issuer'][:38]:40}", ", ".join(
                f"{m['fund']} {m['kind']} {m['change_pct']} ({m['prev_weight']}->{m['weight']}%)" for m in row["moves"]))


if __name__ == "__main__":
    main()
