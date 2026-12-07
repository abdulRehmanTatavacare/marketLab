"""Upstox quotes and intraday replay for the sector map."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from threading import Lock

import pandas as pd
import urllib3

from . import market as M
from . import universe as U
from lab import upstox_market as UP

DAYS = M.DATA / "days"
DAYS.mkdir(exist_ok=True)
S = {"indices": {}, "stocks": {}, "day": {"snaps": []},
     "time": None, "errors": 0}
_REPLAY_LOCK = Lock()
_REPLAY_CACHE = {}


def session_day(now, phase):
    day = now.date()
    if phase == "open":
        return day
    if now.hour * 60 + now.minute < 930:
        day -= timedelta(days=1)
    holidays = M.holidays()
    while not M.is_trading_day(day, holidays):
        day -= timedelta(days=1)
    return day


@lru_cache(maxsize=4)
def _recorded_frames(day):
    try:
        return json.loads((DAYS / f"{day}.json").read_text()).get("snaps", [])
    except (OSError, ValueError):
        return []


def session_frames(day):
    current = S["day"]
    if current.get("date") == day.isoformat() and current["snaps"]:
        return list(current["snaps"])
    if day < M.now_ist().date():
        return _recorded_frames(day)
    try:
        return json.loads((DAYS / f"{day}.json").read_text()).get("snaps", [])
    except (OSError, ValueError):
        return []


def session_quote(row, series, day, *, allow_daily):
    stamp = row.get("time")
    if stamp and datetime.fromtimestamp(stamp, M.IST).date() == day:
        return row
    if allow_daily and series is not None and len(series) > 1 and series.index[-1].date() == day:
        close, previous = map(float, series.iloc[-2:].iloc[::-1])
        if previous > 0 and close > 0:
            return {"last": close, "ltp": close, "pct": (close / previous - 1) * 100}
    return {}


def _candle_moves(symbol, now, day=None):
    bars = UP.candles(symbol, "5m", 8, include_today=M.is_open()).tz_convert(M.IST)
    minutes, _ = M.session_minutes(bars.index)
    closes = bars["close"][(minutes >= 0) & (minutes < 375) & (bars.index + pd.Timedelta(minutes=5) <= now)].dropna()
    if day is None:
        counts = closes.groupby(closes.index.date).size()
        day = next((key for key in reversed(counts.index) if counts[key] >= 2), None)
    current = closes[closes.index.date == day]
    previous = closes[closes.index.date < day] if day else closes.iloc[:0]
    if current.empty or previous.empty or previous.iloc[-1] <= 0:
        return day, {}
    minutes, _ = M.session_minutes(current.index)
    return day, {int(minute) + 5: round(float(move), 3)
                 for minute, move in zip(minutes, (current / previous.iloc[-1] - 1) * 100)}


def replay_session():
    """Prefer recorded frames, otherwise reconstruct the last available session from Upstox."""
    now = M.now_ist()
    phase = M.market_status(now)
    target = session_day(now, phase)
    frames = session_frames(target)
    saved = {"date": target.isoformat(), "source": "Recorded quotes", "snaps": frames} if len(frames) >= 2 else None
    if saved:
        return saved
    with _REPLAY_LOCK:
        if _REPLAY_CACHE.get("date") == target and time.monotonic() < _REPLAY_CACHE["until"]:
            return _REPLAY_CACHE["value"]
        try:
            day, nifty = _candle_moves("NIFTY 50", now, target)
            if day is None or len(nifty) < 2 or saved and saved["date"] >= day.isoformat():
                return saved
            def sector_moves(sector):
                try:
                    return sector["name"], _candle_moves(sector["index"], now, day)[1]
                except (OSError, urllib3.exceptions.HTTPError, KeyError, ValueError):
                    return sector["name"], {}
            with ThreadPoolExecutor(max_workers=5) as pool:
                sectors = dict(pool.map(sector_moves, U.SECTORS))
            frames = [{"m": minute, "nifty": value,
                       "sec": {name: path[minute] for name, path in sectors.items() if minute in path}}
                      for minute, value in sorted(nifty.items())]
            frames = [frame for frame in frames if frame["sec"]]
            result = ({"date": day.isoformat(), "source": "Upstox five-minute candles", "snaps": frames}
                      if len(frames) >= 2 else saved)
            _REPLAY_CACHE.update(date=target, until=time.monotonic() + 300, value=result)
            return result
        except (OSError, urllib3.exceptions.HTTPError, KeyError, ValueError):
            if saved:
                return saved
            raise


def price(sym):
    return S["stocks"].get(sym, {})


def index_value(name):
    return S["indices"].get(name, {})


def record():
    """Every 5 minutes: each sector's move, for the replay and the 30-minute tails."""
    m = M.minute_now()
    if not (0 <= m <= 375):
        return
    d = S["day"]
    if d["snaps"] and d["snaps"][-1]["m"] > m - 5:
        return
    snap = {"m": m, "nifty": index_value("NIFTY 50").get("pct"), "sec": {}}
    for sec in U.SECTORS:
        v = index_value(sec["index"]).get("pct")
        if v is not None:
            snap["sec"][sec["name"]] = v
    d["snaps"].append(snap)
    path = DAYS / f"{d['date']}.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(d))
    temp.replace(path)



def run(log=print):
    day = None
    while True:
        try:
            now = M.now_ist()
            phase = M.market_status(now)
            today = session_day(now, phase)
            if day != today:
                replay = DAYS / f"{today}.json"
                data = json.loads(replay.read_text()) if replay.exists() else {"snaps": []}
                S["day"] = {**data, "date": today.isoformat()}
                day = today
            indices = ["NIFTY 50", *(sector["index"] for sector in U.SECTORS)]
            quotes = UP.quotes([*indices, *U.U["list"]])
            S["indices"] = {name: {**quotes[name], "last": quotes[name]["ltp"]}
                            for name in indices if name in quotes}
            S["stocks"] = {symbol: {**quotes[symbol], "name": info["name"],
                                    "live": M.is_open() and time.time() - (quotes[symbol]["time"] or 0) < 120}
                           for symbol, info in U.U["list"].items() if symbol in quotes}
            S.update(time=datetime.now(timezone.utc).isoformat(timespec="seconds"), errors=0)
            if phase == "open" and S["indices"]:
                record()
        except Exception as error:
            S["errors"] += 1
            log(f"sector Upstox quotes: {error}")
        time.sleep(5 if M.is_open() else 60)
