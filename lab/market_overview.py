"""Upstox index quotes, NSE cash flows, and a rules-based opening outlook."""
import json
import time
from datetime import datetime, time as clock, timedelta
from functools import lru_cache
from statistics import mean
from threading import Lock
from urllib.parse import quote, urlencode

from urllib3.exceptions import HTTPError as ConnectionError

from sx import market
from . import upstox_market as up

GIFT = "GLOBAL_INDEX|SGX NIFTY"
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
CACHE = (0, None)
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


def sentiment(now, quotes, flows, phase, gap):
    def recent(row, seconds):
        return row.get("change_pct") is not None and row.get("time") and (
            0 <= (now - datetime.fromisoformat(row["time"])).total_seconds() <= seconds
        )

    parts = {}
    for name, (_, _, region) in GLOBAL.items():
        row = quotes.get(name, {})
        if recent(row, 36 * 3600):
            parts.setdefault(region, []).append(row["change_pct"])
    scores = []
    notes = []
    if sum(map(len, parts.values())) >= 3 and len(parts) >= 2:
        scores.append((mean(map(mean, parts.values())), 1))
        notes.append("regional index changes")
    domestic = [quotes.get(name, {}) for name in ("NIFTY", "SENSEX")]
    if phase == "open" and all(recent(row, 300) for row in domestic):
        scores.append((mean(row["change_pct"] for row in domestic), 2))
        notes.append("live NIFTY and SENSEX")
    if phase != "open" and gap.get("pct") is not None:
        scores.append((gap["pct"], 2))
        notes.append("GIFT NIFTY since the cash close")
    if not scores:
        return {"label": "Unavailable", "note": "Waiting for fresh domestic quotes or enough recent global markets."}
    if len(flows) == 2 and len({row["date"] for row in flows.values()}) == 1:
        flow_day = next(iter(flows.values()))["date"]
        cash_day = (quotes.get("NIFTY", {}).get("time") or "")[:10]
        turnover = sum(row["buy"] + row["sell"] for row in flows.values())
        if cash_day == flow_day and turnover > 0:
            imbalance = 100 * sum(row["net"] for row in flows.values()) / turnover
            scores.append((max(-1, min(1, imbalance)), 0.2))
            notes.append("latest NSE cash flows")
    score = sum(value * weight for value, weight in scores) / sum(weight for _, weight in scores)
    label = "Bullish" if score >= THRESHOLD else "Bearish" if score <= -THRESHOLD else "Neutral"
    return {"label": label, "note": "Based on " + ", ".join(notes) + "."}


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
            quotes = CACHE[1]["quotes"] if CACHE[1] else {}
            quote_status = "cached quotes" if quotes else "Upstox quotes unavailable"
        flows, flow_status = cash_flows(int(tick // 300))
        phase = market.market_status(now)
        gap = (opening_gap(now, quotes, phase) if quote_status == "Upstox"
               else {"label": "Unavailable", "note": "Waiting for Upstox quotes."})
        data = {
            "quotes": quotes, "benchmarks": list(BENCHMARKS), "global": list(GLOBAL),
            "flows": flows, "flow_status": flow_status, "quote_status": quote_status,
            "phase": phase, "gap": gap, "sentiment": sentiment(now, quotes, flows, phase, gap),
        }
        CACHE = (time.monotonic(), data)
        return data
