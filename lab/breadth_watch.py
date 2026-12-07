"""Market participation and watchlist breakout checks."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import lru_cache
from io import BytesIO
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile, ZipFile

import pandas as pd
import time

from sx import live, market, universe
from . import daily_watchlist, market_overview, upstox_market


def valid(value):
    return value is not None and isfinite(value) and value > 0


def quote_day(quote):
    stamp = quote.get("time")
    return datetime.fromtimestamp(stamp, market.IST).date() if stamp else None


def history(symbol, day):
    return daily_watchlist.completed(
        daily_watchlist.read_history(symbol, universe.U["hist"].get(symbol)), day)


CASH_ARCHIVE = "https://archives.nseindia.com/content/cm/"
CASH_FIELDS = {"OpnPric": "open", "HghPric": "high", "LwPric": "low",
               "ClsPric": "close", "TtlTradgVol": "volume"}


def parse_cash_archive(raw, day):
    with ZipFile(BytesIO(raw)) as archive:
        with archive.open(archive.namelist()[0]) as source:
            rows = pd.read_csv(source, usecols=["TradDt", "TckrSymb", "SctySrs", *CASH_FIELDS])
    rows = rows.loc[(rows["TradDt"] == day.isoformat()) & (rows["SctySrs"] == "EQ")]
    return (rows.drop_duplicates("TckrSymb", keep=False).set_index("TckrSymb")
            [list(CASH_FIELDS)].rename(columns=CASH_FIELDS).dropna())


@lru_cache(maxsize=16)
def cash_archive(day, slot):
    folder = market.DATA / "breadth_cash"
    path = folder / f"{day}.zip"
    try:
        if path.exists():
            try:
                rows = parse_cash_archive(path.read_bytes(), day)
                if not rows.empty:
                    return rows
            except (OSError, ValueError, BadZipFile, IndexError, KeyError):
                pass
        raw = market.get(f"{CASH_ARCHIVE}BhavCopy_NSE_CM_0_0_0_{day:%Y%m%d}_F_0000.csv.zip", 8)
        rows = parse_cash_archive(raw, day)
        if not rows.empty:
            folder.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False) as temporary:
                temporary.write(raw)
            Path(temporary.name).replace(path)
        return rows
    except (OSError, ValueError, BadZipFile, IndexError, KeyError):
        return pd.DataFrame()


@lru_cache(maxsize=2)
def breadth_history(day, slot):
    frames = {symbol: frame for symbol in universe.U["list"]
              if (frame := history(symbol, day)) is not None and len(frame) >= 2}
    if not frames:
        return frames
    for offset in range(4, -1, -1):
        session = day - timedelta(days=offset)
        if not market.is_trading_day(session):
            continue
        stale = {symbol for symbol, frame in frames.items() if frame.index[-1].date() < session}
        if len(stale) <= .05 * len(frames) and session != day:
            continue
        if not stale:
            continue
        official = cash_archive(session, slot)
        for symbol in stale.intersection(official.index):
            frame = frames[symbol]
            bar = official.loc[[symbol]].set_axis([pd.Timestamp(session, tz=frame.index.tz)])
            frames[symbol] = pd.concat([frame, bar]).sort_index()
    return frames


def breadth(now=None):
    now = now or market.now_ist()
    day = market_overview.completed_cash_session(now)
    if not universe.U["list"] or not universe.U["hist"]:
        return {"universe": len(universe.U["list"])}
    frames = breadth_history(day, int(time.time() // 300))
    latest = Counter(frame.index[-1].date() for frame in frames.values())
    if not latest:
        return {"universe": len(universe.U["list"])}
    data_day = max(latest, key=lambda d: (latest[d], d))
    if latest[day] >= .8 * len(universe.U["list"]):
        data_day = day
    prior_day = market_overview.completed_cash_session(
        datetime.combine(data_day, datetime.min.time(), tzinfo=market.IST))
    intraday = market.market_status(now) == "open"
    moves, cash_moves, averages, extremes = Counter(), Counter(), Counter(), Counter()
    for symbol, frame in frames.items():
        frame = daily_watchlist.completed(frame, data_day)
        row = live.price(symbol)
        ltp, prev = row.get("ltp"), row.get("prev")
        if intraday and quote_day(row) == now.date() and 0 <= now.timestamp() - row["time"] <= 120:
            if valid(ltp) and valid(prev):
                moves["up" if ltp > prev else "down" if ltp < prev else "flat"] += 1
        if not intraday and quote_day(row) == day and valid(ltp) and valid(prev):
            cash_moves["up" if ltp > prev else "down" if ltp < prev else "flat"] += 1
        if len(frame) < 2 or frame.index[-1].date() != data_day:
            continue
        close = frame["close"]
        if not intraday and frame.index[-2].date() == prior_day:
            moves["up" if close.iloc[-1] > close.iloc[-2] else
                  "down" if close.iloc[-1] < close.iloc[-2] else "flat"] += 1
        for length in (50, 200):
            if len(close) >= length and close.iloc[-length:].notna().all():
                averages[f"sample{length}"] += 1
                averages[f"above{length}"] += bool(close.iloc[-1] > close.iloc[-length:].mean())
        if len(frame) >= 253:
            high, low = frame["high"].iloc[-253:], frame["low"].iloc[-253:]
            if high.notna().all() and low.notna().all():
                extremes["sample"] += 1
                extremes["highs"] += bool(high.iloc[-1] > high.iloc[:-1].max())
                extremes["lows"] += bool(low.iloc[-1] < low.iloc[:-1].min())
    use_cash_quotes = bool(cash_moves) and (day > data_day or sum(cash_moves.values()) >= sum(moves.values()))
    if use_cash_quotes and sum(cash_moves.values()) >= .8 * len(universe.U["list"]):
        moves = cash_moves
        move_day = day
    else:
        move_day = now.date() if intraday else data_day
    return {"universe": len(universe.U["list"]), "data_day": data_day.isoformat(), "move_day": move_day.isoformat(),
            "latest_completed": day.isoformat(), "live": intraday, "moves": dict(moves),
            "averages": dict(averages), "extremes": dict(extremes)}


@lru_cache(maxsize=256)
def pivot_history(symbol, completed, slot):
    frame = history(symbol, completed)
    if frame is not None and len(frame) >= 21 and frame.index[-1].date() == completed:
        return frame
    try:
        candles = upstox_market.candles(symbol, "1d", 65, through=completed).tz_convert(market.IST)
    except (OSError, ValueError, KeyError):
        return frame
    return daily_watchlist.completed(candles, completed) if len(candles) >= 20 else frame


def pivot_status(frame, quote, now, completed):
    result = {"status": "Pivot unavailable"}
    if frame is None or frame.empty:
        return result
    stamp_day = quote_day(quote)
    price = quote.get("ltp")
    use_quote = stamp_day and stamp_day >= frame.index[-1].date() and valid(price)
    day = stamp_day if use_quote else frame.index[-1].date()
    prior = frame.loc[frame.index.date < day].iloc[-20:]
    if len(prior) < 20 or not prior["high"].notna().all():
        return result
    pivot = float(prior["high"].max())
    price = price if use_quote else float(frame["close"].iloc[-1])
    if not valid(pivot) or not valid(price):
        return result
    basis = prior.index[-1].date()
    expected = market_overview.completed_cash_session(
        datetime.combine(day, datetime.min.time(), tzinfo=market.IST))
    live_session = day > completed
    volume = quote.get("volume") if use_quote else frame["volume"].iloc[-1]
    median = prior["volume"].median() if prior["volume"].notna().all() else None
    ratio = volume / median if valid(volume) and valid(median) else None
    stale = basis != expected or day < completed or (market.market_status(now) == "open" and day != now.date())
    if market.market_status(now) == "open" and use_quote:
        stale = stale or not 0 <= now.timestamp() - quote["time"] <= 120
    confirmed = price > pivot and ratio is not None and ratio >= 1.5 and not stale
    status = ("Older data" if stale else "Above pivot" if price > pivot else "Below pivot" if price < pivot else "At pivot")
    volume_status = ("Confirmed" if confirmed else "Older data" if stale else
                     "Unavailable" if ratio is None else "Building" if live_session and ratio < 1.5 else
                     "Below 1.5×" if ratio < 1.5 else "Above 1.5×")
    return {"status": status, "pivot": round(pivot, 2), "distance_pct": round(100 * (price / pivot - 1), 2),
            "day": day.isoformat(), "basis": basis.isoformat(), "volume_ratio": round(ratio, 2) if ratio is not None else None,
            "volume_status": volume_status, "volume_basis": "Session so far" if live_session else "Full session"}


def watch(symbols):
    now = market.now_ist()
    completed = market_overview.completed_cash_session(now)
    try:
        quotes = upstox_market.quotes(symbols)
    except (OSError, ValueError, KeyError):
        quotes = {}
    slot = int(time.time() // 900)

    def row(symbol):
        quote = quotes.get(symbol) or live.price(symbol)
        return symbol, {**quote, **pivot_status(pivot_history(symbol, completed, slot), quote, now, completed)}

    with ThreadPoolExecutor(max_workers=5) as pool:
        return dict(pool.map(row, symbols))
