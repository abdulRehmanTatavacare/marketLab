"""Publish feed state from a daemon and rehydrate it in HTTP instances."""
import json
from io import StringIO
from pathlib import Path

import pandas as pd
import logging
import threading
import time
from tempfile import NamedTemporaryFile
from datetime import datetime

from pymongo import ReplaceOne
from pymongo.errors import PyMongoError

from sx import market
from . import chain_archive, hosted_state

LOG = logging.getLogger(__name__)
LOCK = threading.Lock()
VERSIONS = {}
NEXT_READ = 0.0


def watch(symbols):
    for symbol in symbols:
        hosted_state.put("quote-watch:" + symbol, symbol, 45)


def watched_symbols():
    try:
        return [item["value"] for item in hosted_state.ephemeral().find({
            "_id": {"$regex": "^quote-watch:"}, "expires_at": {"$gt": hosted_state.utcnow()}},
            projection={"value": 1})]
    except PyMongoError:
        return []


def send_updates(app):
    last_quote = None
    slow_at = history_at = 0.0
    while True:
        try:
            state, rows = app.LIVE_QUOTES.FEED.snapshot()
            signature = (state, max((row["received_at"] for row in rows.values()), default=None))
            if signature != last_quote:
                hosted_state.publish("quotes", {"state": state, "rows": rows})
                last_quote = signature
            with app.SETUPS.UPDATES:
                setups = [row for _, row in app.SETUPS.RESULTS.values()]
                revision = app.SETUPS.REVISION
            if revision != VERSIONS.get("setups"):
                hosted_state.publish("setups", setups)
                VERSIONS["setups"] = revision
            if time.monotonic() >= slow_at:
                with app.F.LOCK:
                    smart = {key: app.F.STATE[key] for key in ("stocks", "indices", "time", "errors")}
                hosted_state.publish("panels", {
                    "smart": smart, "sector": dict(app.L.S), "universe": {key: app.U.U[key] for key in ("list", "cls", "progress")},
                    "swing": app.SW.STATE["live"], "chain_state": app.CHAIN.STREAM.state,
                })
                slow_at = time.monotonic() + 5
            if time.monotonic() >= history_at:
                history = app.U.U["hist"].copy()
                if history:
                    hosted_state.publish("history", {
                        symbol: frame.to_json(orient="split", date_format="iso")
                        for symbol, frame in history.items()})
                sync_reports(upload=True, live_only=True)
                history_at = time.monotonic() + 300
        except (OSError, PyMongoError, ValueError, TypeError) as error:
            LOG.warning("Mongo market-data publish: %s", type(error).__name__)
            time.sleep(4)
        time.sleep(1)


def load_updates(app):
    global NEXT_READ
    with LOCK:
        if time.monotonic() < NEXT_READ:
            return
        NEXT_READ = time.monotonic() + 1
        for key in ("quotes", "setups", "panels"):
            revision, value = hosted_state.snapshot(key)
            if value is None or VERSIONS.get(key) == revision:
                continue
            if key == "quotes":
                feed = app.LIVE_QUOTES.FEED
                with feed.changed:
                    feed.rows, feed.state = value["rows"], value["state"]
                    feed.revision += 1
                    feed.changed.notify_all()
            elif key == "setups":
                for row in value:
                    app.SETUPS.publish(row["symbol"], row["strategy"], datetime.fromisoformat(row["as_of"]), row)
            else:
                with app.F.LOCK:
                    app.F.STATE.update(value["smart"])
                app.L.S.update(value["sector"])
                app.U.U.update(value["universe"])
                app.SW.STATE["live"] = value["swing"]
                app.CHAIN.STREAM.state = value["chain_state"]
            VERSIONS[key] = revision

        snapshot = chain_archive.hosted_latest() if market.is_open() else None
        if snapshot and snapshot["as_of"] != VERSIONS.get("chain"):
            stream = app.CHAIN.STREAM
            with stream.updated:
                if stream.latest and (stream.latest["expiry"] != snapshot["expiry"]
                                      or stream.latest["as_of"][:10] != snapshot["as_of"][:10]):
                    stream.history.clear()
                stream.latest = snapshot
                stream.expiries = [snapshot["expiry"]]
                stream.history.append({"as_of": snapshot["as_of"], "pcr": snapshot["pcr"]})
                stream.state = "streaming"
                stream.revision += 1
                stream.updated.notify_all()
            VERSIONS["chain"] = snapshot["as_of"]


def load_history(app):
    revision, value = hosted_state.snapshot("history")
    if value and VERSIONS.get("history") != revision:
        app.U.U["hist"] = {symbol: pd.read_json(StringIO(frame), orient="split")
                           for symbol, frame in value.items()}
        VERSIONS["history"] = revision


LIVE_REPORTS = ("nifty_gap_forward.json", "nifty_adx25_forward_paper.json")

REPORTS = (
    "personal_swing_exits.json", "swing_summary.json", "nifty_options_backtest.json",
    "lab_summary.json", "intraday_pcr_backtest.json", "nifty_gap_backtest.json",
)


def sync_reports(*, upload=False, live_only=False):
    store = hosted_state.database()["market_lab_reports"]
    paths = [market.DATA / name for name in (LIVE_REPORTS if live_only else (*REPORTS, *LIVE_REPORTS))]
    if upload and not live_only:
        paths += sorted(market.DATA.glob("intraday_*.json"))
        paths += sorted(market.DATA.glob("nifty_gap_*.json"))
    if upload:
        for path in paths:
            if path.is_file():
                payload = hosted_state.encode(json.loads(path.read_text()))
                store.replace_one({"_id": path.name}, {"_id": path.name, "payload": payload}, upsert=True)
        return
    for row in store.find({"_id": {"$in": list(LIVE_REPORTS)}} if live_only else {}):
        name = row["_id"]
        if name not in (*REPORTS, *LIVE_REPORTS) and not (name.startswith(("intraday_", "nifty_gap_")) and name.endswith(".json") and "/" not in name and "\\" not in name):
            continue
        path = market.DATA / name
        if not path.exists() or name in LIVE_REPORTS:
            with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temporary:
                json.dump(hosted_state.decode(row["payload"]), temporary)
            Path(temporary.name).replace(path)


def sync_daily_bars(*, upload=False):
    from . import bars

    store = hosted_state.database()["market_lab_daily_bars"]
    directory = bars.ROOT / "1d"
    directory.mkdir(parents=True, exist_ok=True)
    if upload:
        operations = []
        for path in sorted(directory.glob("*.pkl")):
            frame = pd.read_pickle(path)
            payload = hosted_state.encode(frame.to_json(orient="split", date_format="iso"))
            operations.append(ReplaceOne({"_id": path.stem}, {"_id": path.stem, "payload": payload}, upsert=True))
        if operations:
            store.bulk_write(operations, ordered=False)
        return
    for row in store.find():
        symbol = row["_id"]
        if not isinstance(symbol, str) or not symbol or any(char in symbol for char in ("/", "\\", ".")):
            continue
        path = directory / (symbol + ".pkl")
        if not path.exists():
            frame = pd.read_json(StringIO(hosted_state.decode(row["payload"])), orient="split")
            frame.index = pd.to_datetime(frame.index, utc=True).tz_convert(market.IST)
            frame.to_pickle(path)
