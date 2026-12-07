"""Indicative next-session closing levels from completed index sessions."""
from csv import DictReader
from functools import lru_cache
from io import StringIO
from math import isfinite

import pandas as pd

from sx import market
from . import bars, upstox_market


@lru_cache(maxsize=8)
def completed_history(symbol, day, _bucket):
    frame = bars.load(symbol, "1d")
    if frame is not None and not frame.empty:
        frame = frame.loc[frame.index.date <= day]
    if frame is not None and not frame.empty and frame.index[-1].date() == day:
        return frame
    try:
        recent = upstox_market.candles(symbol, "1d", 14, through=day).tz_convert(market.IST)
    except (OSError, ValueError, KeyError, upstox_market.HTTPError):
        return frame
    if frame is None or frame.empty:
        return recent
    joined = pd.concat([frame, recent]).sort_index(kind="stable")
    return joined.loc[~pd.Index(joined.index.date).duplicated(keep="last") & (joined.index.date <= day)]


@lru_cache(maxsize=8)
def nse_close(day, _bucket):
    url = f"https://archives.nseindia.com/content/indices/ind_close_all_{day:%d%m%Y}.csv"
    try:
        rows = DictReader(StringIO(market.get(url, 4).decode("utf-8-sig")))
        return next((float(row["Closing Index Value"]) for row in rows
                     if row["Index Name"] == "Nifty 50" and row["Index Date"] == day.strftime("%d-%m-%Y")), None)
    except (OSError, ValueError, KeyError):
        return None


def estimate(frame, day, prior_day, latest_close=None):
    if frame is None or frame.empty:
        return {"note": "Waiting for completed daily candles for the reference session."}
    close = frame["close"].astype(float).copy()
    if latest_close is not None and isfinite(latest_close) and latest_close > 0:
        if close.index[-1].date() == day:
            close.iloc[-1] = latest_close
        elif close.index[-1].date() == prior_day:
            close.loc[pd.Timestamp(day, tz=close.index.tz)] = latest_close
    if close.index[-1].date() != day or len(close) < 121:
        return {"note": "Waiting for completed daily candles for the reference session."}
    moves = close.pct_change(fill_method=None).iloc[-120:]
    if not all(map(isfinite, moves)) or (close.iloc[-121:] <= 0).any():
        return {"note": "Waiting for sufficient completed price history."}
    base = float(close.iloc[-1])
    low, center, high = (round(base * (1 + value), 2) for value in moves.quantile([.1, .5, .9]))
    return {"reference": round(base, 2), "reference_date": day.isoformat(),
            "low": low, "estimate": center, "high": high}
