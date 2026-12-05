"""Market data for Personal Space."""
import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from statistics import median
from urllib.parse import urlencode

from sx import calendar, market, news, universe
from . import upstox_market

SWING_EXIT_REPORT = market.DATA / "personal_swing_exits.json"

SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9_&-]{0,23}")
IPO_CALENDAR = "https://www.nseindia.com/market-data/all-upcoming-issues-ipo"


def portfolio_symbols(raw, limit=12):
    symbols = list(dict.fromkeys(raw.split(","))) if raw else []
    if len(symbols) > limit or any(not SYMBOL.fullmatch(symbol) for symbol in symbols):
        raise ValueError(f"Enter up to {limit} NSE stock symbols.")
    return symbols


def portfolio_quotes(raw):
    symbols = portfolio_symbols(raw, limit=24)
    prices = upstox_market.quotes(symbols)
    return {symbol: {**prices.get(symbol, {}),
                     "sector": (universe.U["cls"].get(symbol) or {}).get("sector") or "Unclassified"}
            for symbol in symbols}


def portfolio_news(raw):
    symbols = portfolio_symbols(raw)

    def one(symbol):
        name = (universe.U["cls"].get(symbol) or {}).get("name")
        return [{**row, "symbol": symbol} for row in news.stock(symbol, name)[:4]]
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = [row for group in pool.map(one, symbols) for row in group]
    return sorted(rows, key=lambda row: row["time"], reverse=True)[:24]


@lru_cache(maxsize=2)
def ipo_issues(_bucket):
    rows = market.get_json("https://www.nseindia.com/api/ipo-current-issue", 8)
    if not isinstance(rows, list):
        raise ValueError("Unexpected NSE issue response.")
    latest = {}
    for row in rows:
        symbol = row.get("symbol")
        closing = calendar.nse_date(row.get("issueEndDate"))
        if not symbol or not closing or closing < market.now_ist().date():
            continue
        status = row.get("status") or "Active"
        query = urlencode({"series": row.get("series") or "EQ", "symbol": symbol, "type": status})
        latest[symbol] = {
            "name": row.get("companyName") or symbol, "segment": row.get("segment"),
            "open": row.get("issueStartDate"), "close": row.get("issueEndDate"),
            "price": row.get("issuePrice"), "status": status, "subscription": row.get("noOfTotalMeantcons"),
            "link": "https://www.nseindia.com/market-data/issue-information?" + query,
        }
    for issue in latest.values():
        try:
            demand = float(str(issue["subscription"]).replace(",", ""))
        except (ValueError, TypeError):
            demand = None
        if demand is not None and (not math.isfinite(demand) or demand < 0):
            demand = None
        issue["demand_score"] = round(min(10, 10 * math.log1p(demand) / math.log(21)), 1) if demand is not None else None
        issue["listing_view"] = ("Review price band and institutional demand" if demand is not None and demand >= 5
                                 else "Wait for stronger reported demand" if demand is not None
                                 else "Await exchange subscription data")
    return sorted(latest.values(), key=lambda issue: -(issue["demand_score"] or 0))


def current_ipos():
    return {"issues": ipo_issues(int(time.time() // 300)), "calendar": IPO_CALENDAR}


def swing_exit_report():
    return json.loads(SWING_EXIT_REPORT.read_text())


def next_session(day, sessions, holidays):
    from datetime import timedelta

    while sessions:
        day += timedelta(days=1)
        if market.is_trading_day(day, holidays):
            sessions -= 1
    return day


@lru_cache(maxsize=2)
def swing_target_history(revision):
    import pandas as pd

    trades = pd.read_pickle(market.DATA / "swing_trades.pkl")
    sample = trades[(trades.strat == "VCP tightening break") & (trades.exit == "rr3_40") & trades.mkt_up]
    hits = sample[sample.R >= 3 - 0.3411 / sample.risk]
    return {"sessions": int(hits.days.median()) if len(hits) else None,
            "hits": len(hits), "sample": len(sample)}


def swing_plans(live):
    from datetime import date, time as session_time

    if not live:
        return {"plans": [], "note": "Waiting for the daily VCP scan."}
    trade_file = market.DATA / "swing_trades.pkl"
    try:
        history = swing_target_history(trade_file.stat().st_mtime)
    except (OSError, ValueError, KeyError, TypeError):
        history = {}
    now = market.now_ist()
    today = now.date()
    holidays = market.holidays()
    open_passed = now.time() >= session_time(9, 15)
    plans = []
    for state, rows in (("Triggered", live["signals"]), ("Near trigger", live["forming"])):
        if not live["mkt_up"]:
            break
        for row in rows:
            if not row.get("bar_date"):
                continue
            bar_date = date.fromisoformat(row["bar_date"])
            if bar_date == today and now.time() < session_time(15, 30):
                continue
            if next_session(bar_date, 1, holidays) < today:
                continue
            triggered = state == "Triggered"
            if not row.get("mkt_up") or (not triggered and not 0 < row["dist_pct"] <= 2):
                continue
            entry_day = next_session(bar_date, 1 if triggered else 2, holidays)
            trigger = row.get("p_in") if triggered else row.get("trigger")
            if not trigger or not 0 < row["stop"] < trigger < row["target"]:
                continue
            upside = 100 * (row["target"] / trigger - 1)
            if not 5 <= upside <= 10:
                continue
            eta = history.get("sessions")
            plans.append({
                "symbol": row["sym"], "state": state, "bar_date": str(bar_date),
                "entry_date": str(entry_day), "entry_open_passed": triggered and entry_day == today and open_passed,
                "trigger": trigger, "stop": row["stop"], "target": row["target"],
                "distance_pct": row.get("dist_pct"),
                "target_upside_pct": upside,
                "review_date": str(next_session(entry_day, 4, holidays)),
                "target_date": str(next_session(entry_day, eta - 1, holidays)) if eta and eta <= 10 else None,
                "time_exit": str(next_session(entry_day, 9, holidays)),
            })
    plans.sort(key=lambda row: (row["state"] != "Triggered", row["distance_pct"] or 0,
                                -row["target_upside_pct"], row["symbol"]))
    plans = plans[:5]
    if plans:
        try:
            quotes = upstox_market.quotes([row["symbol"] for row in plans])
        except OSError:
            quotes = {}
        for row in plans:
            quote = quotes.get(row["symbol"], {})
            row["quote"] = quote.get("ltp")
            row["quote_time"] = quote.get("time")
    note = "NIFTY is below its 200-day filter." if not live["mkt_up"] else (
        "Daily VCP scan · target upside of 5–10% before costs, with a 5-session review and 10-session exit."
        if plans else "No fresh VCP setups meet the 5–10% target band.")
    return {"plans": plans, "note": note, "history": history}


def research_pool():
    sectors = {}
    for symbol, row in universe.U["cls"].items():
        if not SYMBOL.fullmatch(symbol) or not row.get("mcap") or not row.get("sector"):
            continue
        group = sectors.setdefault(row["sector"], [])
        group.append((row["mcap"], symbol))
    leaders = [row for group in sectors.values() for row in sorted(group, reverse=True)[:3]]
    return [symbol for _, symbol in sorted(leaders, reverse=True)]


def cached_report(symbol):
    from . import research

    try:
        doc = json.loads((research.DIR / f"{symbol}.json").read_text())
        return doc if time.time() - doc.get("built", 0) <= 7 * 86400 else {}
    except (OSError, ValueError, TypeError):
        return {}


def long_term_picks():
    candidates = []
    classification = universe.U["cls"]
    for symbol in research_pool():
        doc = cached_report(symbol)
        ttm, scores = doc.get("ttm", {}), doc.get("scores", {})
        if (ttm.get("n_q", 0) < 4 or (ttm.get("profit") or 0) <= 0
                or scores.get("Valuation") is None or scores.get("Financial health") is None
                or (doc.get("total") or 0) < 62):
            continue
        sector = classification[symbol]["sector"]
        peers = [row["pe"] for key, row in classification.items()
                 if key != symbol and row.get("sector") == sector and isinstance(row.get("pe"), (int, float))
                 and math.isfinite(row["pe"]) and row["pe"] > 0]
        price, pe = doc.get("ltp"), doc.get("pe")
        peer_pe = median(peers) if len(peers) >= 3 else None
        if not all(isinstance(value, (int, float)) and math.isfinite(value) and value > 0
                   for value in (price, pe, peer_pe)):
            continue
        target = round(price * min(1.15, peer_pe / pe), 2)
        entry_cap = round(min(price, target / 1.12), 2)
        if target <= price:
            continue
        candidates.append({
            "symbol": symbol, "name": doc.get("name"), "sector": doc.get("sector"),
            "score": doc["total"], "pe": pe, "peer_pe": peer_pe,
            "growth": ttm.get("g_pat"), "built": doc["built"], "reference_price": price,
            "entry_cap": entry_cap, "exit_target": target,
            "profit_cr": ttm["profit"], "financial_health": scores["Financial health"],
            "strength": doc.get("swot", {}).get("Strengths", [""])[0],
            "monitor": doc.get("swot", {}).get("Weaknesses", ["Review the next quarterly filing."])[0],
        })
    return sorted(candidates, key=lambda row: (-row["score"], row["symbol"]))[:5]


def scored_dividends():
    from . import bars

    result = calendar.dividends(market.now_ist().date())
    rows = []
    for row in result["dividends"]:
        symbol = row["symbol"]
        data = bars.load(symbol, "1d") if SYMBOL.fullmatch(symbol) else None
        closes = data.close.dropna() if data is not None else []
        price = float(closes.iloc[-1]) if len(closes) else None
        price_date = closes.index[-1].date() if len(closes) else None
        doc = cached_report(symbol)
        if price is None and doc.get("ltp") and doc.get("built"):
            from datetime import datetime

            price = doc["ltp"]
            price_date = datetime.fromtimestamp(doc["built"], market.IST).date()
        fresh = price_date and (market.now_ist().date() - price_date).days <= 7
        event_yield = 100 * row["amount"] / price if fresh and price and row["amount"] else None
        scores, ttm = doc.get("scores", {}), doc.get("ttm", {})
        health = scores.get("Financial health")
        quarters = ttm.get("n_q") or 0
        earnings_yield = 100 / doc["pe"] if (doc.get("pe") or 0) > 0 and (ttm.get("profit") or 0) > 0 else None
        score = None
        if event_yield is not None and health is not None and quarters >= 4:
            score = round(min(4, event_yield * 2) + 3 * ttm["profit_q"] / quarters + .3 * health, 1)
            if earnings_yield is None or event_yield > earnings_yield:
                score = min(score, 4.9)
        verdict = ("Insufficient data" if score is None else "Worth reviewing" if score >= 7
                   else "Watch" if score >= 5 else "Low priority")
        # Scenario: ex-date price drops by the full dividend; allow 0.30% for
        # round-trip friction, 30% dividend tax, and require 0.50% net upside.
        entry_cap = exit_reference = None
        if score is not None and fresh and price and row["amount"]:
            exit_reference = round(price - row["amount"], 2)
            if exit_reference > 0:
                entry_cap = math.floor((exit_reference + .7 * row["amount"]) / 1.008 * 100) / 100
        rows.append({**row, "score": score, "reference_price": price if fresh else None,
                     "entry_cap": entry_cap, "exit_reference": exit_reference, "verdict": verdict, "event_yield": event_yield,
                     "price_date": str(price_date) if price_date else None})
    return {**result, "dividends": rows}


def warm_research():
    from . import research

    symbols = research_pool()
    try:
        symbols += [row["symbol"] for row in calendar.dividends(market.now_ist().date())["dividends"][:12]]
    except (OSError, ValueError, KeyError):
        pass
    for symbol in dict.fromkeys(symbols):
        if not SYMBOL.fullmatch(symbol):
            continue
        try:
            research.report(symbol)
        except (OSError, ValueError, KeyError, TypeError):
            continue
