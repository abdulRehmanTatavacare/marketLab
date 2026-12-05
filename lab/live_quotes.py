"""Shared Upstox V3 LTPC stream for equity and index panels."""
import json
import math
import threading
import time
from collections import Counter
from uuid import uuid4
from urllib.error import HTTPError

import urllib3
import websocket
from google.protobuf.message import DecodeError

from sx import market
from . import upstox_market
from .upstox_feed import FeedResponse, market_socket, read_tokens


class QuoteFeed:
    def __init__(self):
        self.changed = threading.Condition()
        self.revision = 0
        self.rows = {}
        self.watchers = Counter()
        self.state = "waiting"

    def subscribe(self, symbols):
        with self.changed:
            self.watchers.update(symbols)

    def unsubscribe(self, symbols):
        with self.changed:
            self.watchers.subtract(symbols)
            self.watchers = +self.watchers

    def snapshot(self):
        with self.changed:
            return self.state, dict(self.rows)

    def wait(self, previous, timeout=2):
        with self.changed:
            self.changed.wait_for(lambda: self.revision != previous, timeout=timeout)
            return self.revision

    def status(self, state):
        with self.changed:
            if state != self.state:
                self.state = state
                self.revision += 1
                self.changed.notify_all()

    def publish(self, packet, mapping, received):
        response = FeedResponse.FromString(packet)
        updates = {}
        for key, feed in response.feeds.items():
            if not feed.HasField("ltpc") or key not in mapping:
                continue
            tick = feed.ltpc
            if not (math.isfinite(tick.ltp) and tick.ltp > 0):
                continue
            stamp = response.currentTs / 1000 if response.currentTs else None
            prev = tick.cp if math.isfinite(tick.cp) and tick.cp > 0 else None
            row = {"ltp": tick.ltp, "prev": prev, "pct": (tick.ltp / prev - 1) * 100 if prev else None,
                   "time": tick.ltt / 1000 if tick.ltt else None, "feed_at": stamp, "received_at": received}
            for symbol in mapping[key]:
                updates[symbol] = row
        if not updates:
            return
        with self.changed:
            self.rows.update(updates)
            self.state = "streaming"
            self.revision += 1
            self.changed.notify_all()

    def stream(self, token, universe):
        socket = market_socket(token)
        subscribed = set()
        mapping = {}
        try:
            socket.settimeout(1)
            next_refresh = 0
            last_message = time.monotonic()
            while True:
                now = time.monotonic()
                if now >= next_refresh:
                    if not market.is_open():
                        return
                    with self.changed:
                        requested = set(self.watchers)
                    mapping = {}
                    symbols = set(universe()) | requested
                    for symbol in symbols:
                        key = upstox_market.instrument(symbol)
                        if key:
                            mapping.setdefault(key, []).append(symbol)
                    with self.changed:
                        self.rows = {symbol: row for symbol, row in self.rows.items() if symbol in symbols}
                    desired = set(mapping)
                    for method, keys in (("unsub", subscribed - desired), ("sub", desired - subscribed)):
                        if keys:
                            socket.send_binary(json.dumps({"guid": str(uuid4()), "method": method,
                                "data": {"mode": "ltpc", "instrumentKeys": sorted(keys)}}).encode())
                    subscribed = desired
                    next_refresh = now + 2
                try:
                    packet = socket.recv()
                    if not packet:
                        raise OSError("Upstox quote socket closed")
                    last_message = time.monotonic()
                    if isinstance(packet, bytes):
                        self.publish(packet, mapping, time.time())
                except websocket.WebSocketTimeoutException:
                    if time.monotonic() - last_message > 45:
                        raise OSError("Upstox quote stream stalled")
        finally:
            socket.close(timeout=1)

    def run(self, universe):
        rejected = set()
        while True:
            if not market.is_open():
                self.status("closed")
                time.sleep(5)
                continue
            try:
                tokens = list(read_tokens())
                rejected.intersection_update(tokens)
                token = next((candidate for candidate in tokens if candidate not in rejected), None)
                if not token:
                    self.status("token_rejected" if tokens else "token_required")
                else:
                    self.status("connecting")
                    self.stream(token, universe)
            except HTTPError as error:
                if error.code == 401:
                    rejected.add(token)
                    self.status("token_rejected")
                else:
                    self.status("reconnecting")
            except (OSError, urllib3.exceptions.HTTPError, websocket.WebSocketException, DecodeError, ValueError, KeyError):
                self.status("reconnecting")
            time.sleep(5)


def overlay(base, live, market_open):
    if not market_open or not live or time.time() - live["received_at"] > 30:
        return base
    row = dict(base)
    row.update({key: value for key, value in live.items() if value is not None})
    if row.get("prev"):
        row["pct"] = (row["ltp"] / row["prev"] - 1) * 100
    return row


def freshness(state, rows, market_status):
    newest = max((r["feed_at"] for r in rows if r.get("feed_at")), default=None)
    trade = max((r["time"] for r in rows if r.get("time")), default=None)
    if market_status != "open":
        state = "closed"
    elif not newest and trade:
        state = "snapshot"
    return {"state": state, "quote_at": newest or trade, "feed_at": newest}


FEED = QuoteFeed()
