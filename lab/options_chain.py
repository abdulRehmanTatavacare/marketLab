"""Upstox-only option-chain views for the dashboard and chat."""
import threading
import time
from datetime import date, timedelta
from functools import lru_cache
from math import isfinite
from urllib.parse import urlencode

import urllib3

from sx import market
from sm import smc, structure
from .upstox_feed import SPOT, STREAM
from .upstox_market import instrument_candles, request

REST_SOURCE = "Upstox option-chain API"


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _leg(item):
    if not item or not item.get("market_data"):
        return None
    data = item["market_data"]
    oi, prev = data.get("oi"), data.get("prev_oi")
    return {
        "last_price": data.get("ltp"), "open_interest": oi,
        "oi_change": oi - prev if oi is not None and prev is not None else None,
        "volume": data.get("volume"), "iv": (item.get("option_greeks") or {}).get("iv"),
        "bid": data.get("bid_price"), "ask": data.get("ask_price"),
    }


class OptionsChain:
    def __init__(self, symbol, key):
        self.symbol = symbol
        self.key = key
        self.lock = threading.Lock()
        self.expiries = []
        self.day = None
        self.cache = {}
        self.retry_at = 0

    def snapshot(self, expiry=None):
        if expiry is not None and date.fromisoformat(expiry).isoformat() != expiry:
            raise ValueError("Use an expiry in YYYY-MM-DD format.")
        now = market.now_ist()
        session = market.market_status(now)
        streamed = STREAM.snapshot(now, session, expiry) if self.symbol == "NIFTY" else None
        if streamed:
            return streamed
        with self.lock:
            return self._rest(expiry, now, session)

    def _rest(self, expiry, now, session):
        clock = time.monotonic()
        interval = 20 if session == "open" else 300
        error = None
        selected = expiry or next(iter(self.expiries), None)
        try:
            if clock >= self.retry_at:
                if self.day != now.date() or not self.expiries:
                    contracts = request("/v2/option/contract?" + urlencode({"instrument_key": self.key}))
                    self.expiries = sorted({row["expiry"] for row in contracts
                                            if row["expiry"] >= now.date().isoformat()})
                    self.day = now.date()
                    self.cache.clear()
                selected = expiry or next(iter(self.expiries), None)
                if selected in self.expiries and clock - self.cache.get(selected, (-float("inf"),))[0] >= interval:
                    query = urlencode({"instrument_key": self.key, "expiry_date": selected})
                    data = request("/v2/option/chain?" + query)
                    if not data:
                        raise OSError("Upstox returned an empty option chain.")
                    rows = sorted((
                        {"strike": row["strike_price"], "call": _leg(row.get("call_options")),
                         "put": _leg(row.get("put_options"))} for row in data
                    ), key=lambda row: row["strike"])
                    call, put = (
                        sum((row[side] or {}).get("open_interest") or 0 for row in rows)
                        for side in ("call", "put")
                    )
                    self.cache[selected] = (clock, {
                        "rows": rows, "spot": data[0].get("underlying_spot_price"),
                        "call_oi": call, "put_oi": put, "pcr": round(put / call, 4) if call else None,
                        "retrieved_at": market.now_ist().isoformat(),
                    })
            else:
                error = "Upstox option-chain quotes are temporarily unavailable."
        except (urllib3.exceptions.HTTPError, OSError, KeyError, TypeError, ValueError):
            self.retry_at = clock + 30
            error = "Upstox option-chain quotes are temporarily unavailable."
        if selected and self.day == now.date() and selected not in self.expiries:
            raise ValueError(f"This expiry is absent from the Upstox {self.symbol} chain.")
        _, snapshot = self.cache.get(selected, (None, {}))
        status = "unavailable" if not snapshot else "stale" if error else "current" if session == "open" else "market_closed"
        return {"source": REST_SOURCE, "upstox_status": STREAM.state if self.symbol == "NIFTY" else "rest", "refresh_seconds": 20,
                "market": session, "status": status, "error": error, "archive_error": STREAM.archive_error if self.symbol == "NIFTY" else None,
                "expiries": self.expiries, "expiry": selected, "pcr_history": [], **snapshot}


FEED = OptionsChain("NIFTY", SPOT)
CHAINS = {"NIFTY": FEED, "SENSEX": OptionsChain("SENSEX", "BSE_INDEX|SENSEX")}


def snapshot(symbol, expiry=None):
    if symbol not in CHAINS:
        raise ValueError("Select NIFTY or SENSEX.")
    return {"symbol": symbol, **CHAINS[symbol].snapshot(expiry)}


def for_chat(expiry=None, strike=None, include_history=False, *, symbol="NIFTY"):
    data = snapshot(symbol, expiry)
    rows = data.pop("rows", [])
    history = data.pop("pcr_history", [])
    data["rows"] = []
    if strike is not None:
        if _number(strike) is None or strike <= 0:
            raise ValueError("Enter a positive numeric strike.")
        data["rows"] = [row for row in rows if row["strike"] == strike]
        if rows and not data["rows"]:
            data["strike_note"] = "That exact strike was not found for this expiry."
    elif rows:
        spot = data.get("spot") or rows[len(rows) // 2]["strike"]
        data["rows"] = sorted(sorted(rows, key=lambda row: abs(row["strike"] - spot))[:11],
                                  key=lambda row: row["strike"])
    if include_history:
        data["pcr_history"] = history[-30:]
    data["note"] = "PCR is put OI divided by call OI across all returned strikes for this expiry. " \
                       "The source distinguishes Upstox WebSocket data from Upstox REST quotes. REST quotes have a retrieval time only."
    return data


@lru_cache(maxsize=32)
def strike_contracts(symbol, expiry, session_date):
    key = CHAINS[symbol].key
    query = urlencode({"instrument_key": key, "expiry_date": expiry})
    return {(row["strike_price"], row["instrument_type"]): row["instrument_key"]
            for row in request("/v2/option/contract?" + query)
            if row.get("expiry") == expiry and row.get("instrument_key")}


def buy_setup(frame, interval, now):
    """Screen completed option premium bars for long entry scenarios."""
    minutes = int(interval[:-1]) if interval.endswith("m") else None
    session = market.market_status(now)
    if minutes:
        duration = timedelta(minutes=minutes)
        frame = frame.loc[frame.index + duration <= now]
    elif session == "open":
        frame = frame.loc[frame.index.tz_convert(market.IST).date < now.date()]
    close = frame["close"]
    indicators = {f"ema{n}": round(float(structure.ema(close, n).iloc[-1]), 2)
                  if len(close) >= n else None for n in (9, 20, 100)}
    rsi = float(structure.rsi(close).iloc[-1]) if len(close) >= 15 else None
    indicators["rsi14"] = round(rsi, 2) if rsi is not None and isfinite(rsi) else None
    result = {"state": "wait", "strategy": None, "session": session, "indicators": indicators,
              "candle_at": frame.index[-1].tz_convert(market.IST).isoformat() if len(frame) else None}
    if len(close) < 100:
        return {**result, "reason": "EMA 100 needs at least 100 completed candles."}
    if session != "open":
        return {**result, "reason": "The market is closed. Indicators describe the last completed candles."}
    if minutes is None:
        return {**result, "reason": "Daily indicators are context. Select an intraday interval to screen a buy setup."}
    if now - (frame.index[-1] + duration) > 2 * duration:
        return {**result, "reason": "The latest completed premium candle is stale."}

    entry = round(float(close.iloc[-1]), 2)
    fast, slow, anchor = (indicators[f"ema{n}"] for n in (9, 20, 100))
    if not (entry > fast > slow > anchor and rsi is not None and 50 <= rsi <= 70):
        return {**result, "reason": "Premium trend and momentum need price above EMA 9, EMA 9 above EMA 20 and EMA 100 in order, and RSI 14 between 50 and 70."}
    last = frame.iloc[-1]
    previous_high = frame["high"].iloc[-11:-1].max()
    if entry > previous_high:
        strategy = "10-bar breakout"
    elif last.low <= slow < entry and entry > last.open and close.iloc[-2] <= fast:
        strategy = "EMA 20 pullback and reclaim"
    else:
        return {**result, "reason": "Trend qualifies, but there is no 10-bar breakout or EMA 20 pullback and reclaim."}
    stop = round(float(frame["low"].tail(5).min()), 2)
    if not 0 < stop < entry:
        return {**result, "reason": "No valid premium stop below the entry reference."}
    risk = round(entry - stop, 2)
    target = round(entry + 2 * risk, 2)
    return {**result, "state": "candidate", "strategy": strategy, "entry": entry, "stop": stop,
            "target": target, "risk_per_unit": risk, "gross_reward_risk": 2,
            "reason": "The completed candle passed the premium trend, RSI and entry rules."}


def strike_chart(symbol, expiry, strike, side, interval):
    if symbol not in CHAINS or side not in ("CE", "PE") or interval not in ("1m", "5m", "15m", "60m", "1d"):
        raise ValueError("Select a supported index, option type and interval.")
    if not expiry or date.fromisoformat(expiry).isoformat() != expiry:
        raise ValueError("Select an expiry in YYYY-MM-DD format.")
    today = market.now_ist().date()
    if expiry < today.isoformat():
        raise ValueError("This chart supports active contracts. Select an unexpired expiry.")
    strike = float(strike or 0)
    if not isfinite(strike) or strike <= 0:
        raise ValueError("Select a valid strike.")
    key = strike_contracts(symbol, expiry, today).get((strike, side))
    if not key:
        raise ValueError("Upstox did not list this contract for the selected expiry.")
    days = {"1m": 5, "5m": 7, "15m": 14, "60m": 30, "1d": 90}[interval]
    frame = instrument_candles(key, interval, days).dropna(subset=["open", "high", "low", "close"])
    frame = frame.loc[frame["close"] > 0]
    read = smc.read(frame.assign(volume=frame["volume"].fillna(0)), 2 if interval in ("1m", "5m") else 3)
    if read and interval == "1d":
        for level in ("or_hi", "or_lo"):
            read["liquidity"].pop(level, None)
        read["chart"]["vwap"] = []
        read.pop("vwap", None)
        read.pop("buyers_pct", None)
    return {"symbol": symbol, "expiry": expiry, "strike": strike, "side": side, "interval": interval,
            "source": "Upstox historical and intraday candles", "read": read,
            "buy_setup": buy_setup(frame, interval, market.now_ist()),
            "candles": [{"time": int(t.timestamp()), "open": row.open, "high": row.high,
                         "low": row.low, "close": row.close}
                        for t, row in frame.iterrows()]}
