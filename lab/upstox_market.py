"""Upstox instruments, synchronized quote batches, and chart candles."""
import gzip
import json
from datetime import timedelta
from functools import lru_cache
from urllib.parse import quote, urlencode
from urllib.error import HTTPError

import pandas as pd

from sx import market
from .upstox_feed import _get, read_tokens
from .upstox_oauth import HTTP

INDEX_ALIASES = {
    "NIFTY": "NIFTY 50", "BANKNIFTY": "NIFTY BANK", "SENSEX": "SENSEX",
    "FINNIFTY": "NIFTY FIN SERVICE", "MIDCPNIFTY": "NIFTY MID SELECT",
    "NIFTY INDIA RAILWAYS PSU": "NIFTY RAILWAYSPSU",
    "NIFTY HEALTHCARE INDEX": "NIFTY HEALTHCARE",
    "NIFTY INFRASTRUCTURE": "NIFTY INFRA",
    "NIFTY CONSUMER DURABLES": "NIFTY CONSR DURBL",
    "NIFTY INDIA TOURISM": "NIFTY IND TOURISM",
    "NIFTY INDIA DEFENCE": "NIFTY IND DEFENCE",
    "NIFTY CAPITAL MARKETS": "NIFTY CAPITAL MKT",
    "NIFTY FINANCIAL SERVICES": "NIFTY FIN SERVICE",
    "^NSEI": "NIFTY 50", "^NSEBANK": "NIFTY BANK", "^BSESN": "SENSEX",
}


@lru_cache(maxsize=2)
def _master(day):
    keys, names, derivatives = {}, {}, set()
    for exchange in ("NSE", "BSE"):
        url = f"https://assets.upstox.com/market-quote/instruments/exchange/{exchange}.json.gz"
        result = HTTP.request("GET", url, timeout=15, retries=False, redirect=False)
        if result.status != 200:
            raise OSError(f"Upstox instrument master returned HTTP {result.status}")
        for item in json.loads(gzip.decompress(result.data)):
            segment, key = item["segment"], item["instrument_key"]
            if segment.endswith("_INDEX"):
                keys[item["name"].upper()] = key
                keys[item["trading_symbol"].upper()] = key
            elif segment == "NSE_EQ" and item["instrument_type"] in {"EQ", "BE", "BZ", "RR", "REIT", "INVIT"}:
                symbol = item["trading_symbol"]
                keys[symbol], names[symbol] = key, item["name"]
            elif segment == "NSE_FO" and item.get("underlying_type") == "EQUITY":
                derivatives.add(item.get("underlying_key"))
    return keys, {symbol: name for symbol, name in names.items() if keys[symbol] in derivatives}, names


def instruments():
    return _master(market.now_ist().date())


def instrument(symbol):
    keys = instruments()[0]
    return keys.get(INDEX_ALIASES.get(symbol, symbol), keys.get(symbol))


def request(path):
    rejected = None
    for token in read_tokens():
        try:
            return _get(path, token)
        except HTTPError as error:
            if error.code not in (401, 403):
                raise
            rejected = error
    if rejected:
        raise rejected
    raise OSError("Configure an Upstox market-data token.")


def quotes(symbols):
    mapping = {symbol: instrument(symbol) for symbol in symbols}
    keys = list(dict.fromkeys(key for key in mapping.values() if key))
    rows = {}
    for offset in range(0, len(keys), 100):
        query = urlencode({"instrument_key": ",".join(keys[offset:offset + 100])})
        result = request("/v2/market-quote/quotes?" + query)
        rows.update((row["instrument_token"], row) for row in result.values())
    out = {}
    for symbol, key in mapping.items():
        if key not in rows:
            continue
        row = rows[key]
        last = row["last_price"]
        prev = last - row["net_change"] if row.get("net_change") is not None else None
        stamp = row.get("last_trade_time")
        stamp = int(stamp) / 1000 if stamp and int(stamp) > 0 else None
        out[symbol] = {
            "ltp": last, "prev": prev, "pct": (last / prev - 1) * 100 if prev else None,
            "time": stamp, **{field: (row.get("ohlc") or {}).get(field) for field in ("open", "high", "low")},
            "volume": row.get("volume"), "value_cr": (row.get("average_price") or 0) * (row.get("volume") or 0) / 1e7,
        }
    return out


def candles(symbol, interval, days, include_today=True, *, through=None):
    return instrument_candles(instrument(symbol), interval, days, include_today, through=through)


def instrument_candles(key, interval, days, include_today=True, *, through=None):
    columns = ["open", "high", "low", "close", "volume"]
    if not key:
        return pd.DataFrame(columns=columns, index=pd.DatetimeIndex([], tz="UTC"))
    unit, length = ("days", 1) if interval == "1d" else ("minutes", int(interval[:-1]))
    today = market.now_ist().date()
    last = through or today
    start = last - timedelta(days=days)
    end = min(last, today - timedelta(days=1))
    suffix = f"{quote(key, safe='')}/{unit}/{length}"
    rows = []
    max_days = 27 if unit == "minutes" and length <= 15 else 85 if unit == "minutes" else days
    while end >= start:
        first = max(start, end - timedelta(days=max_days - 1))
        rows.extend(request(f"/v3/historical-candle/{suffix}/{end}/{first}")["candles"])
        end = first - timedelta(days=1)
    if include_today and last == today:
        rows.extend(request(f"/v3/historical-candle/intraday/{suffix}")["candles"])
    df = pd.DataFrame([row[:6] for row in rows], columns=["timestamp", *columns])
    df.index = pd.DatetimeIndex(pd.to_datetime(df.pop("timestamp"), utc=True))
    return df.loc[~df.index.duplicated(keep="last")].sort_index()
