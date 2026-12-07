"""Upstox index quotes, NSE cash flows, and a rules-based opening outlook."""
import json
import re
import time
from datetime import datetime, time as clock, timedelta
from functools import lru_cache
from math import isfinite
from statistics import mean
from threading import Lock
from urllib.parse import quote, urlencode

from urllib3.exceptions import HTTPError as ConnectionError

from sx import market
from . import bars, closing_outlook, upstox_market as up

GIFT = "GLOBAL_INDEX|SGX NIFTY"
GIFT_FALLBACK_URL = "https://www.kotakneo.com/indices/global-indices/gift-nifty/"
GIFT_FALLBACK_QUOTE = re.compile(
    r"As of (\d{1,2}:\d{2} [AP]M) IST on (\d{1,2} [A-Za-z]+ \d{4}), "
    r"GIFT Nifty is trading at ([\d,]+(?:\.\d+)?)"
)
BENCHMARKS = {
    "NIFTY": ("NSE_INDEX|Nifty 50", 0),
    "NIFTY 500": ("NSE_INDEX|Nifty 500", 0),
    "MIDCAP 150": ("NSE_INDEX|NIFTY MIDCAP 150", 0),
    "SMALLCAP 250": ("NSE_INDEX|NIFTY SMLCAP 250", 0),
    "SENSEX": ("BSE_INDEX|SENSEX", 0),
    "GIFT NIFTY": (GIFT, 120),
}
GLOBAL = {
    "S&P 500": ("GLOBAL_INDEX|^GSPC", 20, "US"),
    "Dow Jones": ("GLOBAL_INDEX|^DJI", 20, "US"),
    "Nasdaq": ("GLOBAL_INDEX|IXIX", 20, "US"),
    "FTSE 100": ("GLOBAL_INDEX|^FTSE", 900, "Europe"),
    "DAX": ("GLOBAL_INDEX|^GDAXI", 900, "Europe"),
    "CAC 40": ("GLOBAL_INDEX|^FCHI", 900, "Europe"),
    "Nikkei 225": ("GLOBAL_INDEX|^N225", 900, "Asia"),
    "Hang Seng": ("GLOBAL_INDEX|^HSI", 900, "Asia"),
}
FLOW_FILE = market.DATA / "overview_cash_flows.json"
FLOW_URL = "https://www.nseindia.com/api/fiidiiTradeReact"
LOCK = Lock()
CACHE = (0, None, {})
THRESHOLD = 0.25
LIVE_GAP_THRESHOLD = 0.35


def index_quotes(names=None):
    definitions = {**BENCHMARKS, **GLOBAL}
    if names is not None:
        definitions = {name: definitions[name] for name in names}
    query = urlencode({"instrument_key": ",".join(item[0] for item in definitions.values())})
    rows = {row["instrument_token"]: row for row in up.request("/v3/market-quote/quotes?" + query).values()}
    result = {}
    for name, (key, delay, *_) in definitions.items():
        row = rows.get(key, {})
        price, change = row.get("last_price"), row.get("net_change")
        previous = price - change if price is not None and change is not None else row.get("prev_close_price")
        stamp = int(row.get("last_trade_time") or 0)
        ohlc = row.get("ohlc") or {}
        result[name] = {
            "price": price, "change_pct": (price / previous - 1) * 100 if price and previous else None,
            "previous": previous, "open": ohlc.get("open"), "delay": delay,
            "time": datetime.fromtimestamp(stamp / 1000, market.IST).isoformat() if stamp > 0 else None,
        }
    return result


@lru_cache(maxsize=4)
def recent_gift_bars(day, _bucket):
    key = quote(GIFT, safe="")
    last = day - timedelta(days=1)
    paths = (f"/v3/historical-candle/intraday/{key}/minutes/1",
             f"/v3/historical-candle/{key}/minutes/1/{last}/{day - timedelta(days=4)}")
    candidates = []
    for path in paths:
        try:
            rows = up.request(path)["candles"]
            candidates.extend((datetime.fromisoformat(stamp).astimezone(market.IST) + timedelta(minutes=1), close)
                              for stamp, _, _, _, close, *_ in rows if valid_price(close))
        except (OSError, ConnectionError, KeyError, TypeError, ValueError):
            continue
    return candidates


def valid_price(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value > 0


def refresh_gift(row, now, tick):
    stamp = datetime.fromisoformat(row["time"]) if row.get("time") else None
    if stamp and valid_price(row.get("price")) and timedelta() <= now - stamp <= timedelta(seconds=180):
        return row
    candidates = [(time, price) for time, price in recent_gift_bars(now.date(), int(tick // 60))
                  if time <= now and (not stamp or time > stamp or not valid_price(row.get("price")))]
    if not candidates:
        return row
    candle_time, price = max(candidates, key=lambda pair: pair[0])
    previous = row.get("previous")
    if not stamp or candle_time.date() != stamp.date():
        previous = None
    return {**row, "price": price, "time": candle_time.isoformat(), "previous": previous,
            "change_pct": 100 * (price / previous - 1) if valid_price(previous) else None,
            "price_kind": "1-minute candle close"}


@lru_cache(maxsize=4)
def published_gift_quote(_bucket):
    try:
        page = market.get(GIFT_FALLBACK_URL, 4).decode("utf-8")
        clock_time, date, price = GIFT_FALLBACK_QUOTE.search(page).groups()
        stamp = datetime.strptime(f"{date} {clock_time}", "%d %B %Y %I:%M %p")
        return {"price": float(price.replace(",", "")), "time": stamp.replace(tzinfo=market.IST).isoformat(),
                "source": "Kotak Neo", "price_kind": "Published quote"}
    except (OSError, ConnectionError, ValueError, AttributeError):
        return {}


def display_gift_quote(upstox, cached, now, tick):
    candidates = [upstox, cached]
    stamp = upstox.get("time")
    if not stamp or not valid_price(upstox.get("price")) or now - datetime.fromisoformat(stamp) > timedelta(minutes=3):
        candidates.append(published_gift_quote(int(tick // 60)))
    eligible = [(datetime.fromisoformat(row["time"]), row) for row in candidates
                if row.get("time") and valid_price(row.get("price"))]
    return max((item for item in eligible if item[0] <= now), key=lambda item: item[0],
               default=(None, {}))[1]


def gift_spread(quotes):
    gift, nifty = quotes.get("GIFT NIFTY", {}), quotes.get("NIFTY", {})
    if not all(valid_price(row.get("price")) and row.get("time") for row in (gift, nifty)):
        return None
    return {"points": round(gift["price"] - nifty["price"], 2), "nifty_time": nifty["time"]}


@lru_cache(maxsize=4)
def cash_flows(_bucket):
    try:
        rows = market.get_json(FLOW_URL, 6)
        values = {}
        for row in rows:
            category = {"FII/FPI": "FII/FPI", "DII": "DII"}.get(row["category"])
            if category:
                values[category] = {
                    "date": datetime.strptime(row["date"], "%d-%b-%Y").date().isoformat(),
                    **{name: float(row[field].replace(",", "")) for name, field in
                       (("buy", "buyValue"), ("sell", "sellValue"), ("net", "netValue"))},
                }
        if len(values) != 2:
            raise ValueError("NSE cash-flow rows are incomplete")
    except (OSError, ValueError, TypeError, KeyError):
        try:
            return json.loads(FLOW_FILE.read_text()), "cached"
        except (OSError, ValueError):
            return {}, "unavailable"
    try:
        temp = FLOW_FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(values, allow_nan=False))
        temp.replace(FLOW_FILE)
    except OSError:
        pass
    return values, "provisional"


@lru_cache(maxsize=8)
def gift_at_cash_close(day, _bucket):
    key = quote(GIFT, safe="")
    path = f"/v3/historical-candle/{key}/minutes/5/{day}/{day}"
    candles = up.request(path)["candles"]
    for row in candles:
        stamp = datetime.fromisoformat(row[0]).astimezone(market.IST)
        if stamp.date() == day and stamp.time() == clock(15, 25) and row[4] > 0:
            return float(row[4])
    return None


def opening_gap(now, quotes, phase):
    nifty, gift = quotes.get("NIFTY", {}), quotes.get("GIFT NIFTY", {})
    if not nifty.get("time"):
        return {"label": "Unavailable", "note": "NIFTY quote timestamp unavailable."}
    cash_stamp = datetime.fromisoformat(nifty["time"])
    if phase == "open" and cash_stamp.date() == now.date():
        if nifty.get("previous") and nifty.get("open"):
            move = 100 * (nifty["open"] / nifty["previous"] - 1)
            label = gap_label(move)
            return {"label": label, "pct": move, "note": "Actual NIFTY open vs. previous cash close."}
        return {"label": "Unavailable", "note": "Waiting for the NIFTY opening print."}
    if phase == "open":
        return {"label": "Unavailable", "note": "Waiting for the NIFTY opening print."}
    if not gift.get("time") or not gift.get("price"):
        return {"label": "Unavailable", "note": "GIFT NIFTY quote unavailable."}
    gift_stamp = datetime.fromisoformat(gift["time"])
    age = (now - gift_stamp).total_seconds()
    close = datetime.combine(cash_stamp.date(), clock(15, 30), market.IST)
    if cash_stamp < close - timedelta(minutes=2) or gift_stamp <= close or not 0 <= age <= gift["delay"] + 300:
        return {"label": "Unavailable", "note": "Waiting for a fresh GIFT NIFTY quote after the last cash close."}
    try:
        base = gift_at_cash_close(close.date(), int(time.monotonic() // 900))
    except (OSError, ConnectionError, ValueError, KeyError):
        base = None
    if not base:
        return {"label": "Unavailable", "note": "GIFT NIFTY candle at the last cash close is unavailable."}
    move = 100 * (gift["price"] / base - 1)
    return {"label": gap_label(move, LIVE_GAP_THRESHOLD), "pct": move,
            "note": f"Indicative NIFTY gap from GIFT NIFTY's move since {close:%d %b} at 15:30 IST."}


def gap_label(move, threshold=THRESHOLD):
    if move >= threshold:
        return "Gap up"
    if move <= -threshold:
        return "Gap down"
    return "Flat"


@lru_cache(maxsize=4)
def nifty_history(_bucket):
    frame = bars.load("NIFTY", "1d")
    if frame is None or frame.empty:
        return None
    frame = frame[["open", "close"]].sort_index().copy()
    frame.index = frame.index.date
    return frame.loc[~frame.index.duplicated(keep="last")]


def completed_cash_session(now):
    day = now.date() - timedelta(days=now.time() < clock(15, 30))
    holidays = market.holidays()
    while not market.is_trading_day(day, holidays):
        day -= timedelta(days=1)
    return day


def outlook_session(now, phase):
    day = now.date()
    if phase == "open":
        return {"date": day.isoformat(), "mode": "live"}
    if now.time() >= clock(15, 30):
        day += timedelta(days=1)
    holidays = market.holidays()
    while not market.is_trading_day(day, holidays):
        day += timedelta(days=1)
    return {"date": day.isoformat(), "mode": "forecast"}


def nifty_structure(now, nifty, tick):
    day = completed_cash_session(now)
    history = nifty_history(int(tick // 300))
    if history is None:
        return None
    history = history.loc[history.index <= day].copy()
    stamp = datetime.fromisoformat(nifty["time"]) if nifty.get("time") else None
    if (stamp and stamp.date() == day and stamp.time() >= clock(15, 30)
            and stamp <= now and valid_price(nifty.get("price"))):
        history.loc[day, ["open", "close"]] = [nifty.get("open"), nifty["price"]]
    if len(history) < 20 or history.index[-1] != day:
        return None
    close = history["close"]
    average = close.rolling(20).mean()
    momentum = close.pct_change(5)
    regime = (close > average).astype(int) + (momentum > 0).astype(int) - 1
    # Match earlier completed sessions to the current trend regime. Every outcome
    # is the following session's open versus the signal session's close.
    next_gap = 100 * (history["open"].shift(-1) / close - 1)
    matches = next_gap[(regime == regime.iloc[-1]) & average.notna()].dropna().tail(120)
    structure = (f"{day:%d %b} close {100 * (close.iloc[-1] / average.iloc[-1] - 1):+.2f}% vs 20-day average"
                 f" · 5-session move {100 * momentum.iloc[-1]:+.2f}%")
    return {"date": day, "close": float(close.iloc[-1]), "direction": int(regime.iloc[-1]),
            "note": structure, "gaps": matches}


def evidence_score(votes, possible_weight):
    weight = sum(weight for _, weight in votes)
    score = sum(direction * weight for direction, weight in votes) / weight
    direction = 1 if score >= 0.25 else -1 if score <= -0.25 else 0
    agreement = sum(weight for vote, weight in votes if vote == direction) / weight
    return direction, round(100 * (weight / possible_weight) * agreement)


def opening_hypothesis(gap, structure, gift, now, phase, *, global_move=None):
    if phase == "open":
        return gap
    votes, notes = [], []
    if gap.get("pct") is not None:
        votes.append(({"Gap up": 1, "Gap down": -1}.get(gap["label"], 0), 3))
        notes.append(gap["note"].rstrip("."))
    if structure:
        votes.append((structure["direction"], 1))
        notes.append(structure["note"])
        gaps = structure["gaps"]
        if len(gaps) >= 20:
            up_share = (gaps >= THRESHOLD).mean()
            down_share = (gaps <= -THRESHOLD).mean()
            flat_share = 1 - up_share - down_share
            direction = 0 if flat_share >= max(up_share, down_share) else 1 if up_share > down_share else -1
            votes.append((direction, 1))
            historical = {-1: ("gap down", down_share), 0: ("flat", flat_share), 1: ("gap up", up_share)}
            label, share = historical[direction]
            notes.append(f"{share:.0%} {label} across {len(gaps)} comparable opens")
        if gap.get("pct") is None and gift.get("time") and valid_price(gift.get("price")):
            stamp = datetime.fromisoformat(gift["time"])
            cash_close = datetime.combine(structure["date"], clock(15, 30), market.IST)
            if cash_close < stamp <= now:
                basis = 100 * (gift["price"] / structure["close"] - 1)
                votes.append((1 if basis >= LIVE_GAP_THRESHOLD else -1 if basis <= -LIVE_GAP_THRESHOLD else 0, 1))
                notes.append(f"GIFT futures vs cash close {basis:+.2f}% ({stamp:%d %b %H:%M} IST)")
    # Regional moves corroborate the opening cues. Alone they are a market
    # sentiment input, with no direct basis for an opening gap call.
    if not votes:
        return gap
    if global_move is not None:
        votes.append((1 if global_move >= THRESHOLD else -1 if global_move <= -THRESHOLD else 0, 1))
        notes.append(f"regional indices {global_move:+.2f}%")
    direction, confidence = evidence_score(votes, 6 if global_move is not None else 5)
    return {"label": {-1: "Gap down", 0: "Flat", 1: "Gap up"}[direction],
            "confidence": confidence, "note": " · ".join(notes)}


def recent_change(row, now, seconds):
    return row.get("change_pct") is not None and row.get("time") and (
        0 <= (now - datetime.fromisoformat(row["time"])).total_seconds() <= seconds
    )


def regional_move(now, quotes):
    parts = {}
    for name, (_, _, region) in GLOBAL.items():
        row = quotes.get(name, {})
        if recent_change(row, now, 36 * 3600):
            parts.setdefault(region, []).append(row["change_pct"])
    if sum(map(len, parts.values())) >= 3 and len(parts) >= 2:
        return mean(map(mean, parts.values()))
    return None


def sentiment(now, quotes, flows, phase, gap, structure=None, *, score_flows=False):
    scores = []
    notes = []
    global_move = regional_move(now, quotes)
    if global_move is not None:
        scores.append((global_move, 2))
        notes.append(f"regional indices {global_move:+.2f}%")
    domestic = [quotes.get(name, {}) for name in ("NIFTY", "SENSEX")]
    if phase == "open" and all(recent_change(row, now, 300) for row in domestic):
        scores.append((mean(row["change_pct"] for row in domestic), 2))
        notes.append("live NIFTY and SENSEX")
        broad = [quotes.get(name, {}) for name in ("NIFTY 500", "MIDCAP 150", "SMALLCAP 250")]
        changes = [row["change_pct"] for row in broad if recent_change(row, now, 300)]
        if len(changes) >= 2:
            broad_move = mean(changes)
            scores.append((broad_move, 1))
            notes.append(f"live broader India indices {broad_move:+.2f}%")
    elif phase == "open":
        notes.append("Fresh domestic quotes unavailable")
    if phase != "open" and gap.get("pct") is not None:
        scores.append((gap["pct"], 1))
        notes.append("GIFT NIFTY since the cash close")
    if structure:
        scores.append((structure["direction"] * THRESHOLD * 2, 1))
        notes.append(structure["note"])
    flow_day = completed_cash_session(now).isoformat() if flows else None
    if all(flows.get(key, {}).get("date") == flow_day and key in flows for key in ("FII/FPI", "DII")):
        net = sum(flows[key]["net"] for key in ("FII/FPI", "DII"))
        if score_flows:
            scores.append((max(-1, min(1, net / 2000)), 1))
        notes.append(f"FII/DII net ₹{net:+,.0f} cr ({flow_day})")
    if not scores:
        return {"label": "Unavailable", "note": "Waiting for recent market quotes or NIFTY daily history."}
    score = sum(value * weight for value, weight in scores) / sum(weight for _, weight in scores)
    label = "Bullish" if score >= THRESHOLD else "Bearish" if score <= -THRESHOLD else "Neutral"
    votes = [(1 if value >= THRESHOLD else -1 if value <= -THRESHOLD else 0, weight)
             for value, weight in scores]
    direction = {"Bullish": 1, "Bearish": -1}.get(label, 0)
    possible_weight = (6 if phase == "open" else 4) + int(score_flows)
    confidence = round(100 * sum(weight for vote, weight in votes if vote == direction) / possible_weight)
    return {"label": label, "confidence": confidence, "note": " · ".join(notes)}


def closing_forecasts(now, phase, quotes, tick):
    if phase == "open":
        target = outlook_session(now.replace(hour=15, minute=30), "closed")["date"]
        waiting = {"note": "Updates after today’s closing data is available."}
        return {"date": target, "NIFTY": waiting, "SENSEX": waiting}
    day = completed_cash_session(now)
    prior = completed_cash_session(datetime.combine(day, clock(), tzinfo=market.IST))
    result = {"date": outlook_session(now, phase)["date"]}
    for symbol in ("NIFTY", "SENSEX"):
        quote = quotes.get(symbol, {})
        stamp = datetime.fromisoformat(quote["time"]) if quote.get("time") else None
        cash_close = (quote["price"] if stamp and stamp.date() == day and stamp.time() >= clock(15, 30)
                      and valid_price(quote.get("price")) else None)
        bucket = int(tick // 300)
        if symbol == "NIFTY":
            cash_close = closing_outlook.nse_close(day, bucket) or cash_close
        frame = closing_outlook.completed_history(symbol, day, bucket)
        result[symbol] = closing_outlook.estimate(frame, day, prior, cash_close)
    return result


def snapshot():
    global CACHE
    with LOCK:
        tick = time.monotonic()
        if CACHE[1] and tick - CACHE[0] < 15:
            return CACHE[1]
        now = market.now_ist()
        try:
            quotes = index_quotes()
            quote_status = "Upstox"
        except (OSError, ConnectionError, ValueError, KeyError):
            quotes = CACHE[2] if CACHE[1] else {}
            quote_status = "cached quotes" if quotes else "Upstox quotes unavailable"
        if "GIFT NIFTY" in quotes:
            gift = refresh_gift(quotes["GIFT NIFTY"], now, tick)
            quotes = {**quotes, "GIFT NIFTY": gift}
        flows, flow_status = cash_flows(int(tick // 300))
        phase = market.market_status(now)
        gap = (opening_gap(now, quotes, phase) if quote_status == "Upstox"
               else {"label": "Unavailable", "note": "Waiting for Upstox quotes."})
        gift = display_gift_quote(quotes.get("GIFT NIFTY", {}),
                                  CACHE[1]["quotes"].get("GIFT NIFTY", {}) if CACHE[1] else {},
                                  now, tick)
        display_quotes = {**quotes, "GIFT NIFTY": gift}
        structure = nifty_structure(now, quotes.get("NIFTY", {}), tick)
        outlook = opening_hypothesis(gap, structure, gift, now, phase, global_move=regional_move(now, quotes))
        data = {
            "quotes": display_quotes, "benchmarks": list(BENCHMARKS), "global": list(GLOBAL),
            "flows": flows, "flow_status": flow_status, "quote_status": quote_status,
            "phase": phase, "session": outlook_session(now, phase), "gap": outlook, "gift_spread": gift_spread(display_quotes),
            "sentiment": sentiment(now, quotes, flows, phase, gap, structure),
            "closing_outlook": closing_forecasts(now, phase, quotes, tick),
        }
        CACHE = (time.monotonic(), data, quotes)
        return data
