"""Upstox-only option-chain views for the dashboard and chat."""
import threading
import time
from datetime import date
from urllib.parse import urlencode

import urllib3

from sx import market
from .upstox_feed import SPOT, STREAM
from .upstox_market import request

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


def for_chat(expiry=None, strike=None, include_history=False):
    snapshot = FEED.snapshot(expiry)
    rows = snapshot.pop("rows", [])
    history = snapshot.pop("pcr_history")
    snapshot["rows"] = []
    if strike is not None:
        if _number(strike) is None or strike <= 0:
            raise ValueError("Enter a positive numeric strike.")
        snapshot["rows"] = [row for row in rows if row["strike"] == strike]
        if rows and not snapshot["rows"]:
            snapshot["strike_note"] = "That exact strike was not found for this expiry."
    elif rows:
        spot = snapshot.get("spot") or rows[len(rows) // 2]["strike"]
        snapshot["rows"] = sorted(sorted(rows, key=lambda row: abs(row["strike"] - spot))[:11],
                                  key=lambda row: row["strike"])
    if include_history:
        snapshot["pcr_history"] = history[-30:]
    snapshot["note"] = "PCR is put OI divided by call OI across all returned strikes for this expiry. " \
                       "The source distinguishes Upstox WebSocket data from Upstox REST quotes. REST quotes have a retrieval time only."
    return snapshot
