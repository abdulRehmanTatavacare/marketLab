"""Read-only Upstox V3 stream for the nearest NIFTY expiry."""
import json
import logging
import math
import os
import sqlite3
import threading
import time
from collections import deque
from datetime import date, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from io import BytesIO
from uuid import uuid4

import urllib3
import websocket
from google.protobuf.message import DecodeError
from pymongo.errors import PyMongoError
from upstox_client.feeder.proto.MarketDataFeedV3_pb2 import FeedResponse

from sx import market
from . import chain_archive, upstox_oauth

ROOT = Path(__file__).resolve().parent.parent
SPOT = "NSE_INDEX|Nifty 50"
SOURCE = chain_archive.UPSTOX_SOURCE
TOKEN_NAMES = ("UPSTOX_ANALYTICS_TOKEN", "UPSTOX_ACCESS_TOKEN")
LOG = logging.getLogger(__name__)


def read_tokens():
    values = {}
    for file in (ROOT / ".env", ROOT / ".env.local"):
        try:
            for line in file.read_text().splitlines():
                name, sep, value = line.strip().removeprefix("export ").partition("=")
                if sep and name.strip() in TOKEN_NAMES:
                    values[name.strip()] = value.strip().strip("'\x22")
        except OSError:
            continue
    analytics, manual = (os.getenv(name, "").strip() or values.get(name, "") for name in TOKEN_NAMES)
    if analytics:
        yield analytics
    oauth = upstox_oauth.access_token()
    for token in dict.fromkeys((oauth, manual)):
        if token and token != analytics:
            yield token


def access_token():
    return next(read_tokens(), "")


def _get(path, token):
    url = "https://api.upstox.com" + path
    response = upstox_oauth.HTTP.request(
        "GET", url, headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
        redirect=False, retries=False, timeout=10,
    )
    if response.status != 200:
        raise HTTPError(url, response.status, response.reason, response.headers, BytesIO(response.data))
    return json.loads(response.data)["data"]


def market_socket(token):
    url = _get("/v3/feed/market-data-feed/authorize", token)["authorized_redirect_uri"]
    target = urlsplit(url)
    if target.scheme != "wss" or not target.hostname or not (
        target.hostname == "upstox.com" or target.hostname.endswith(".upstox.com")
    ) or target.username or target.password:
        raise ValueError("Unexpected Upstox WebSocket host")
    # Use the SDK's protobuf definitions with a TLS-verified WebSocket.
    return websocket.create_connection(url, timeout=10, redirect_limit=0)

def _http_state(error):
    if error.code == 403:
        try:
            detail = json.loads(error.read(4096))
            if isinstance(detail, dict) and detail.get("cloudflare_error") is True:
                return "access_blocked"
        except (OSError, ValueError):
            pass
    return "token_rejected" if error.code in (401, 403) else "reconnecting"


def instruments(contracts, today):
    grouped = {}
    for contract in contracts:
        expiry = date.fromisoformat(contract["expiry"])
        key, side = contract["instrument_key"], contract["instrument_type"]
        strike = contract["strike_price"]
        if expiry < today or not key.startswith("NSE_FO|") or side not in ("CE", "PE"):
            continue
        if not isinstance(strike, (int, float)) or not math.isfinite(strike) or strike <= 0:
            continue
        grouped.setdefault(expiry.isoformat(), {})[key] = (strike, "call" if side == "CE" else "put")
    return dict(sorted(grouped.items()))


class ChainBook:
    def __init__(self, expiry, contracts):
        self.expiry = expiry
        self.contracts = contracts
        self.quotes = {}
        self.spot = None
        self.timestamp = 0
        self.last_published = 0

    def apply(self, packet):
        message = FeedResponse.FromString(packet)
        if not message.feeds or message.currentTs < self.timestamp:
            return
        for key, feed in message.feeds.items():
            if key == SPOT:
                price = feed.fullFeed.indexFF.ltpc.ltp if feed.HasField("fullFeed") else feed.ltpc.ltp
                if price > 0:
                    self.spot = price
                continue
            if key not in self.contracts or not feed.fullFeed.HasField("marketFF"):
                continue
            item = feed.fullFeed.marketFF
            depth = item.marketLevel.bidAskQuote
            self.quotes[key] = {
                "last_price": item.ltpc.ltp or None, "open_interest": item.oi,
                "oi_change": None, "volume": item.vtt, "iv": None,
                "bid": depth[0].bidP or None if depth else None,
                "ask": depth[0].askP or None if depth else None,
            }
        self.timestamp = message.currentTs

    def snapshot(self):
        second = self.timestamp // 1000
        if self.spot is None or second <= self.last_published or len(self.quotes) != len(self.contracts):
            return None
        rows = {}
        totals = {"call": 0, "put": 0}
        for key, (strike, side) in self.contracts.items():
            row = rows.setdefault(strike, {"strike": strike, "call": None, "put": None})
            row[side] = leg = self.quotes[key]
            totals[side] += leg["open_interest"]
        self.last_published = second
        return {
            "source": SOURCE, "expiry": self.expiry, "spot": self.spot,
            "as_of": datetime.fromtimestamp(second, market.IST).isoformat(),
            "provider_at": datetime.fromtimestamp(self.timestamp / 1000, market.IST).isoformat(timespec="milliseconds"),
            "call_oi": totals["call"], "put_oi": totals["put"],
            "pcr": round(totals["put"] / totals["call"], 4) if totals["call"] > 0 else None,
            "call_oi_change": None, "put_oi_change": None,
            "rows": [rows[key] for key in sorted(rows)],
        }


class UpstoxStream:
    def __init__(self, recorder=chain_archive.save):
        self.recorder = recorder
        self.lock = threading.Lock()
        self.updated = threading.Condition(self.lock)
        self.revision = 0
        self.state = "token_required"
        self.expiries = []
        self.latest = None
        self.history = deque(maxlen=1200)
        self.archive_error = None

    def _state(self, value):
        with self.lock:
            self.state = value

    def snapshot(self, now, session, expiry=None):
        with self.lock:
            return self._snapshot(now, session, expiry)

    def _snapshot(self, now, session, expiry):
        data = self.latest
        if (session != "open" or self.state != "streaming" or not data
                or expiry not in (None, data["expiry"])
                or not 0 <= (now - datetime.fromisoformat(data["as_of"])).total_seconds() <= 5):
            return None
        return {**data, "status": "current", "market": session, "error": None,
                "archive_error": self.archive_error, "expiries": list(self.expiries),
                "pcr_history": list(self.history), "upstox_status": self.state, "refresh_seconds": 1}

    def wait_for_snapshot(self, revision):
        with self.updated:
            changed = self.updated.wait_for(lambda: revision != self.revision, timeout=10)
            if not changed:
                return revision, None
            now = market.now_ist()
            return self.revision, self._snapshot(now, market.market_status(now), None)

    def publish(self, snapshot, received):
        as_of = datetime.fromisoformat(snapshot["as_of"])
        if received.date() != as_of.date() or not 0 <= (received - as_of).total_seconds() <= 5:
            return False
        snapshot = {**snapshot, "received_at": received.isoformat(timespec="milliseconds")}
        archive_error = None
        try:
            self.recorder(snapshot, received, True, True)
        except (OSError, sqlite3.Error, PyMongoError):
            archive_error = "Upstox snapshot storage is temporarily unavailable."
            if not self.archive_error:
                LOG.exception("Could not archive Upstox snapshot")
        with self.lock:
            if self.latest and (self.latest["expiry"] != snapshot["expiry"] or
                                self.latest["as_of"][:10] != snapshot["as_of"][:10]):
                self.history.clear()
            self.latest = snapshot
            point = {"as_of": snapshot["as_of"], "pcr": snapshot["pcr"]}
            if (self.history and
                    int(datetime.fromisoformat(self.history[-1]["as_of"]).timestamp()) // 20 == int(as_of.timestamp()) // 20):
                self.history[-1] = point
            else:
                self.history.append(point)
            self.archive_error = archive_error
            self.state = "streaming"
            self.revision += 1
            self.updated.notify_all()
        return True

    def _stream(self, token):
        today = market.now_ist().date()
        contracts = _get("/v2/option/contract?" + urlencode({"instrument_key": SPOT}), token)
        expiries = instruments(contracts, today)
        if not expiries:
            raise ValueError("No NIFTY contracts")
        expiry = next(iter(expiries))
        with self.lock:
            self.expiries = list(expiries)
        book = ChainBook(expiry, expiries[expiry])
        with_socket = market_socket(token)
        try:
            with_socket.settimeout(0.2)
            keys = [SPOT, *book.contracts]
            with_socket.send_binary(json.dumps({
                "guid": str(uuid4()), "method": "sub",
                "data": {"mode": "full", "instrumentKeys": keys},
            }).encode())
            next_market_check = 0
            last_snapshot_at = time.monotonic()
            while True:
                now = time.monotonic()
                if now >= next_market_check:
                    if not market.is_open() or market.now_ist().date() != today:
                        break
                    next_market_check = now + 15
                try:
                    packet = with_socket.recv()
                    if not packet:
                        raise OSError("Upstox socket closed")
                    if isinstance(packet, bytes):
                        book.apply(packet)
                except websocket.WebSocketTimeoutException:
                    pass
                now = time.monotonic()
                snapshot = book.snapshot()
                if snapshot and self.publish(snapshot, market.now_ist()):
                    last_snapshot_at = now
                if now - last_snapshot_at > 45:
                    raise OSError("Upstox snapshot stalled")
        finally:
            with_socket.close(timeout=1)

    def run(self):
        rejected = set()
        while True:
            tokens = list(read_tokens())
            rejected.intersection_update(tokens)
            token = next((candidate for candidate in tokens if candidate not in rejected), None)
            if not token:
                self._state("token_rejected" if tokens else "token_required")
                time.sleep(10)
                continue
            if not market.is_open():
                self._state("market_closed")
                time.sleep(10)
                continue
            self._state("connecting")
            try:
                self._stream(token)
            except HTTPError as error:
                state = _http_state(error)
                self._state(state)
                if state == "access_blocked":
                    # A provider access block requires intervention, not reconnects.
                    return
                if state == "token_rejected":
                    rejected.add(token)
                elif error.code == 429:
                    time.sleep(60)
            except (OSError, ValueError, KeyError, TypeError, DecodeError, urllib3.exceptions.HTTPError,
                    websocket.WebSocketException):
                # WebSocket exceptions can contain a signed connection URL.
                self._state("reconnecting")
            time.sleep(15)


STREAM = UpstoxStream()
