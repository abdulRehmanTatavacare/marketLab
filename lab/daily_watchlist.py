"""NIFTY 500 same-session upside screen based on completed daily bars."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import lru_cache
from math import isfinite
import re
from statistics import median
import time

from sx import live, market, news, universe
from . import bars, live_quotes, market_overview as overview

SIZE = 10
LIQUIDITY = 5e7
UP = re.compile(r"\b(?:beats estimates|raises guidance|wins? (?:an? )?order|upgrade[ds]?|profit (?:jumps|surges))\b", re.I)
DOWN = re.compile(r"\b(?:misses estimates|cuts guidance|downgrade[ds]?|default[eds]?|profit (?:falls|drops)|fraud)\b", re.I)


def clip(value, low, high):
    return max(low, min(high, value))


def read_history(symbol, fallback):
    frames = [frame for frame in (fallback, bars.load(symbol, "1d")) if frame is not None and not frame.empty]
    if not frames:
        return None
    return max(frames, key=lambda frame: (frame.index[-1].date(), len(frame)))


def completed(frame, day):
    if frame is None:
        return None
    return frame.loc[(frame.index.date <= day) & ~frame.index.duplicated(keep="last")].sort_index()


def features(symbol, name, industry, frame, day, nifty_return):
    if frame is None or len(frame) < 61 or frame.index[-1].date() != day:
        return None
    last = frame.iloc[-61:]
    close, high, volume = (last[key] for key in ("close", "high", "volume"))
    turnover = float((close * volume).iloc[-20:].median())
    if not isfinite(turnover) or turnover < LIQUIDITY or min(close.iloc[-21:]) <= 0:
        return None
    upside = (high / close.shift(1) - 1).iloc[-60:].dropna()
    if len(upside) < 55:
        return None
    hit3, hit5 = (float((upside >= threshold - 1e-10).mean() * 100) for threshold in (.03, .05))
    if hit3 < 15:
        return None
    relative = float(100 * (close.iloc[-1] / close.iloc[-6] - 1)) - nifty_return
    prior_volume = float(volume.iloc[-21:-1].median())
    volume_ratio = float(volume.iloc[-1] / prior_volume) if prior_volume > 0 else 0
    breakout = float(100 * (close.iloc[-1] / high.iloc[-21:-1].max() - 1))
    momentum = float(100 * (close.iloc[-1] / close.iloc[-2] - 1))
    if not all(map(isfinite, (hit3, hit5, relative, volume_ratio, breakout, momentum))):
        return None
    score = (clip(hit3 * .55 + hit5 * .3, 0, 42) + clip(relative * 2, -20, 20)
             + clip((volume_ratio - 1) * 8, -8, 12) + clip(10 + breakout * 2, 0, 13)
             - max(0, abs(momentum) - 5))
    return {"symbol": symbol, "name": name, "industry": industry, "close": round(float(close.iloc[-1]), 2),
            "hit3": round(hit3, 1), "hit5": round(hit5, 1), "sample": len(upside),
            "relative": round(relative, 2), "volume_ratio": round(volume_ratio, 2),
            "breakout_pct": round(breakout, 2), "turnover_cr": round(turnover / 1e7, 1), "score": score}


def company_catalyst(row, now):
    # Match the ticker or the issuer's distinctive first two words. Search results
    # alone can contain unrelated articles, particularly for short symbols.
    words = re.findall(r"[a-z0-9]+", row["name"].lower())[:2]
    name = r"\b" + r"\W+".join(map(re.escape, words)) + r"\b" if words else r"(?!)"
    ticker = r"(?<![A-Z0-9])" + re.escape(row["symbol"]) + r"(?![A-Z0-9])"
    for item in news.stock(row["symbol"], row["name"]):
        title = item["title"]
        stamp = datetime.fromisoformat(item["time"])
        if not timedelta() <= now - stamp <= timedelta(days=2):
            continue
        if not (re.search(name, title, re.I) or (len(row["symbol"]) >= 4 and re.search(ticker, title))):
            continue
        up, down = bool(UP.search(title)), bool(DOWN.search(title))
        if up != down:
            return {**item, "direction": "negative" if down else "positive"}
    return None


@lru_cache(maxsize=4)
def screen(_slot):
    now = market.now_ist()
    completed_day = overview.completed_cash_session(now)
    target = overview.outlook_session(now, market.market_status(now))["date"]
    history = universe.U["hist"]
    stocks = universe.U["list"]
    benchmark = completed(read_history("NIFTY", history.get("IDX:NIFTY 50")), completed_day)
    if benchmark is None or len(benchmark) < 6 or not stocks:
        return {"session": target, "picks": [], "note": "Waiting for the NIFTY 500 universe and daily price history."}
    frames = {symbol: completed(read_history(symbol, history.get(symbol)), completed_day)
              for symbol in stocks}
    counts = Counter(frame.index[-1].date() for frame in frames.values()
                     if frame is not None and len(frame) >= 61)
    latest_stock_day = next((day for day in reversed(benchmark.index.date)
                             if counts[day] >= .8 * len(stocks)), None)
    if latest_stock_day is None:
        return {"session": target, "picks": [], "note": "Waiting for daily history covering at least 80% of the universe."}
    day = latest_stock_day
    closes = completed(benchmark, day)["close"]
    if len(closes) < 6:
        return {"session": target, "picks": [], "note": "Waiting for matching NIFTY 50 history."}
    nifty_return = 100 * float(closes.iloc[-1] / closes.iloc[-6] - 1)
    candidates, industry_strength = [], defaultdict(list)
    for symbol, info in stocks.items():
        frame = completed(frames[symbol], day)
        row = features(symbol, info["name"], info.get("industry") or "Other", frame, day, nifty_return)
        if row:
            candidates.append(row)
            industry_strength[row["industry"]].append(row["relative"])
    for row in candidates:
        peers = industry_strength[row["industry"]]
        if len(peers) >= 3:
            row["industry_relative"] = round(median(peers), 2)
            row["score"] += clip(row["industry_relative"], -6, 6)
    shortlist = sorted(candidates, key=lambda row: (-row["score"], row["symbol"]))[:15]
    try:
        market_view = overview.snapshot()
        sentiment = market_view["sentiment"]
        as_of = market_view.get("session", {}).get("date")
        market_bias = sentiment["label"] if as_of == target else "Unavailable"
        market_note = sentiment["note"] if as_of == target else ""
    except (OSError, ValueError, KeyError):
        market_bias, market_note = "Unavailable", ""
    with ThreadPoolExecutor(max_workers=5) as pool:
        catalysts = list(pool.map(lambda row: company_catalyst(row, now), shortlist))
    for row, catalyst in zip(shortlist, catalysts):
        row["catalyst"] = catalyst
        if catalyst:
            row["score"] += 5 if catalyst["direction"] == "positive" else -10
        if market_bias == "Bearish":
            row["score"] -= clip((row["hit3"] - 20) / 5, 0, 8)
        row["score"] = round(row["score"], 1)
    picks = sorted(shortlist, key=lambda row: (-row["score"], row["symbol"]))[:SIZE]
    return {"session": target, "data_session": day.isoformat(), "latest_completed_session": completed_day.isoformat(),
            "market_bias": market_bias, "market_note": market_note, "nifty_5d": round(nifty_return, 2), "eligible": len(candidates),
            "picks": picks, "note": (
                f"Older-data watchlist. Last completed session: {completed_day.isoformat()}."
                if day < completed_day else ("No stocks cleared the screen." if not picks else ""))}


def snapshot():
    # History loads asynchronously at startup. Do not cache the startup empty state.
    if not universe.U["list"] or not universe.U["hist"]:
        return {"picks": [], "note": "Waiting for the NIFTY 500 universe and daily price history."}
    result = screen(int(time.time() // 900))
    if not result["picks"]:
        return result
    now = market.now_ist()
    phase = market.market_status(now)
    _, streaming = live_quotes.FEED.snapshot()
    return {**result, "picks": [
        {**row, **price_levels(row, result, now, phase, streaming.get(row["symbol"]))}
        for row in result["picks"]
    ]}


def price_levels(row, result, now, phase, stream_quote):
    symbol = row["symbol"]
    cutoff = overview.completed_cash_session(now)
    frame = completed(read_history(symbol, universe.U["hist"].get(symbol)), cutoff)
    close, close_day = row["close"], result["data_session"]
    if frame is not None and not frame.empty:
        value = float(frame["close"].iloc[-1])
        if isfinite(value) and value > 0:
            close, close_day = value, frame.index[-1].date().isoformat()

    snapshots = (live.price(symbol), stream_quote or {})
    quotes = [q for q in snapshots if q.get("ltp", 0) and q["ltp"] > 0 and isfinite(q["ltp"])
              and q.get("time") and 0 <= now.timestamp() - q["time"]]
    quote = max(quotes, key=lambda q: q["time"], default={})
    stamp = datetime.fromtimestamp(quote["time"], market.IST) if quote else None
    on_session = stamp and stamp.date().isoformat() == result["session"]
    previous = quote.get("prev")
    if on_session and previous and isfinite(previous) and previous > 0:
        close, close_day = previous, cutoff.isoformat()
    use_quote = stamp and stamp.date().isoformat() >= close_day
    fresh = use_quote and on_session and phase == "open" and now.timestamp() - quote["time"] <= 120
    return {"price": round(quote["ltp"] if use_quote else close, 2),
            "price_label": ("Live quote" if fresh else "Last Upstox quote") if use_quote else "Last close",
            "price_at": stamp.isoformat() if use_quote else close_day,
            "move_base": round(close, 2), "move_base_date": close_day,
            "move_3": round(close * 1.03, 2), "move_5": round(close * 1.05, 2)}
