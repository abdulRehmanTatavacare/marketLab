"""Deterministic intraday paper setups backed by Upstox data."""
import json
import math
import threading
import time
from datetime import date, time as session_time
from urllib.parse import urlencode

import pandas as pd
import urllib3

from sx import market
from . import upstox_market as up
from .options_backtest import order_fees

SYMBOLS = ("NIFTY", "SENSEX")
STRATEGIES = {"opening-range": 0.20, "dow": 0.12, "dow-pullback": 0.12}
DOW_HOLD_MINUTES = 25
REFRESH = 15
BROKERAGE = 20
SLIPPAGE = 0.5
SOURCE = "Upstox"
UPDATES = threading.Condition()
RESULTS = {}
REVISION = 0


def trend(bars, now, *, opening_minutes=15, bar_minutes=5):
    step = pd.Timedelta(minutes=bar_minutes)
    count = opening_minutes // bar_minutes
    today = bars[(bars.index.date == now.date()) & (bars.index.time >= session_time(9, 15))]
    today = today[today.index + step <= now]
    if len(today) < max(4, count + 1) or now - today.index[-1] > 2 * step:
        return "Neutral", "Waiting for fresh completed bars and the opening range.", {}
    completed = bars[bars.index + step <= now]
    closes = completed["close"]
    fast = closes.ewm(span=9, adjust=False).mean().iloc[-1]
    slow = closes.ewm(span=21, adjust=False).mean().iloc[-1]
    opening = today.iloc[:count]
    expected = pd.date_range(now.normalize() + pd.Timedelta(hours=9, minutes=15), periods=count, freq=step)
    if (opening_minutes != 15 or bar_minutes != 5) and not opening.index.equals(expected):
        return "Neutral", "Opening-range candles unavailable.", {}
    high, low = opening["high"].max(), opening["low"].min()
    close = today["close"].iloc[-1]
    values = {"bar_at": today.index[-1].isoformat(), "close": round(float(close), 2),
              "ema9": round(float(fast), 2), "ema21": round(float(slow), 2),
              "opening_high": round(float(high), 2), "opening_low": round(float(low), 2)}
    if close > high and close > fast > slow:
        return "Bullish", "The completed close is above the opening range and both EMAs are aligned upward.", values
    if close < low and close < fast < slow:
        return "Bearish", "The completed close is below the opening range and both EMAs are aligned downward.", values
    return "Neutral", "Opening-range breakout and EMA alignment do not agree.", values


def opening_range_retest(bars, now, *, bar_minutes=5):
    """Require the first successful retest after a separate breakout close."""
    bias, _, values = trend(bars, now, bar_minutes=bar_minutes)
    note = "Waiting for the first retest and reclaim after a separate opening-range breakout."
    if bias == "Neutral":
        return bias, note, values
    step = pd.Timedelta(minutes=bar_minutes)
    opening_count = 15 // bar_minutes
    today = bars.loc[now.normalize() + pd.Timedelta(hours=9, minutes=15):now - step]
    if len(today) < opening_count + 2 or (today.index[1:] - today.index[:-1] != step).any():
        return "Neutral", note, values
    bullish = bias == "Bullish"
    field = "high" if bullish else "low"
    boundary = today.iloc[:opening_count][field].max()
    closes = today.iloc[opening_count:]["close"]
    outside = closes > boundary if bullish else closes < boundary
    if not outside.iloc[-2]:
        return "Neutral", note, values
    inside = (~outside.iloc[:-1]).to_numpy().nonzero()[0]
    breakout = opening_count + (inside[-1] + 1 if len(inside) else 0)
    touches = today["low"] <= boundary if bullish else today["high"] >= boundary
    if not touches.iloc[-1] or touches.iloc[breakout + 1:-1].any():
        return "Neutral", note, values
    return bias, "The first retest touched the opening-range boundary and closed back outside with EMA alignment.", values


def dow_structure(bars, now, *, bar_minutes=5):
    """Confirm each swing with two subsequent completed bars."""
    period = pd.Timedelta(minutes=bar_minutes)
    today = bars[(bars.index.date == now.date()) & (bars.index.time >= session_time(9, 15))]
    today = today[today.index + period <= now]
    if len(today) < 8 or today.index[-1] + period <= now - period:
        return "Neutral", {}
    if (today.index[1:] - today.index[:-1] != period).any():
        return "Neutral", {}
    highs, lows = today["high"].to_numpy(), today["low"].to_numpy()
    swing_highs = [highs[i] for i in range(2, len(today) - 2)
                   if highs[i] > max(*highs[i-2:i], *highs[i+1:i+3])]
    swing_lows = [lows[i] for i in range(2, len(today) - 2)
                  if lows[i] < min(*lows[i-2:i], *lows[i+1:i+3])]
    bar = today.iloc[-1]
    values = {**{key: float(bar[key]) for key in ("open", "high", "low", "close")},
              "bar_at": today.index[-1].isoformat(), "prior": float(today.iloc[-2]["close"])}
    if min(len(swing_highs), len(swing_lows)) < 2:
        return "Neutral", values
    h0, h1 = swing_highs[-2:]
    l0, l1 = swing_lows[-2:]
    values.update(swing_high=float(h1), swing_low=float(l1))
    if h1 > h0 and l1 > l0:
        return "Bullish", values
    if h1 < h0 and l1 < l0:
        return "Bearish", values
    return "Neutral", values


def dow_trend(bars, now):
    bias, values = dow_structure(bars, now)
    note = "Waiting for aligned swings and a fresh momentum close through the last swing."
    if bias == "Neutral":
        return bias, note, values
    high, low, close = (values[key] for key in ("high", "low", "close"))
    span = high - low
    if span <= 0:
        return "Neutral", note, values
    body = (close - values["open"]) / span
    if bias == "Bullish" and values["prior"] <= values["swing_high"] < close and body >= .5 and close >= high - span / 3:
        return bias, "Higher highs and higher lows, followed by a strong close through the last swing high.", values
    if bias == "Bearish" and values["prior"] >= values["swing_low"] > close and body <= -.5 and close <= low + span / 3:
        return bias, "Lower highs and lower lows, followed by a strong close through the last swing low.", values
    return "Neutral", note, values


def dow_pullback(minutes, now, structure, *, structure_label="five-minute"):
    bias, values = structure
    note = f"Waiting for a one-minute pullback and continuation within confirmed {structure_label} Dow structure."
    if bias == "Neutral":
        return bias, note, values
    step = pd.Timedelta(minutes=1)
    stamps = pd.date_range(end=now.floor("min") - step, periods=3, freq=step)
    recent = minutes.reindex(stamps)
    if recent["close"].isna().any():
        return "Neutral", "Waiting for three consecutive completed one-minute candles.", values
    first, pullback, trigger = (row for _, row in recent.iterrows())
    values = {**values, "bar_at": stamps[-1].isoformat(), "close": float(trigger["close"])}
    if (bias == "Bullish" and pullback.close < first.close and pullback.low > values["swing_low"]
            and trigger.close > pullback.high and trigger.close > trigger.open):
        return bias, "A one-minute continuation close reclaimed the pullback high within higher-high/higher-low structure.", values
    if (bias == "Bearish" and pullback.close > first.close and pullback.high < values["swing_high"]
            and trigger.close < pullback.low and trigger.close < trigger.open):
        return bias, "A one-minute continuation close broke the pullback low within lower-high/lower-low structure.", values
    return "Neutral", note, values


def direction(bars, now, strategy):
    return dow_trend(bars, now) if strategy == "dow" else trend(bars, now)


def fees(symbol, premium, lot, day, side):
    values = order_fees(premium, lot, day, BROKERAGE, side)
    if symbol == "SENSEX":
        exchange = premium * lot * 0.000325
        ipft = premium * lot * (0.000005 if day < date(2026, 3, 1) else 0.000000001)
        values["gst"] += 0.18 * (exchange + ipft - values["exchange"] - values["ipft"])
        values.update(exchange=exchange, ipft=ipft)
    return sum(values.values())


def levels(symbol, bid, ask, lot, tick, day, strategy="opening-range"):
    entry = round(math.ceil((ask + SLIPPAGE) / tick - 1e-9) * tick, 2)
    stop = round(math.floor((entry * (1 - STRATEGIES[strategy])) / tick) * tick, 2)
    if not 0 < stop < bid:
        return None
    entry_cost = fees(symbol, entry, lot, day, "buy")

    def net(exit_bid):
        fill = max(tick, exit_bid - SLIPPAGE)
        return (fill - entry) * lot - entry_cost - fees(symbol, fill, lot, day, "sell")

    risk = -net(stop)
    targets = []
    for ratio in (2, 3, 4):
        # Add room for estimated exit slippage and fees, then round up to a valid tick.
        take = entry + (ratio * risk + entry_cost) / lot + SLIPPAGE
        for _ in range(8):
            take = round(math.ceil(take / tick - 1e-9) * tick, 2)
            profit = net(take)
            if profit >= ratio * risk:
                break
            take += (ratio * risk - profit) / lot + tick
        else:
            return None
        targets.append({"premium": take, "net_reward": round(profit, 2), "rr": round(profit / risk, 3)})
    return {"entry": entry, "stop": stop, "risk_per_lot": round(risk, 2), "targets": targets}


def choose(symbol, bias, contracts, expiry, rows, now, strategy="opening-range"):
    side = "call" if bias == "Bullish" else "put"
    eligible = []
    for row in rows:
        option = row.get(side + "_options") or {}
        key = option.get("instrument_key")
        contract = contracts.get(key)
        data = option.get("market_data") or {}
        bid, ask = data.get("bid_price") or 0, data.get("ask_price") or 0
        spot = row["underlying_spot_price"]
        if (not contract or not 0 < bid <= ask or spot <= 0 or data.get("ask_qty", 0) < contract["lot_size"]
                or (ask - bid) / ask > 0.03 or abs(row["strike_price"] - spot) / spot > 0.01
                or not data.get("oi") or not data.get("volume")):
            continue
        eligible.append((abs(row["strike_price"] - spot), (ask - bid) / ask, row, key, contract, data))
    # Check actual option trade timestamps for a few competitive strikes in one quote request.
    shortlisted = sorted(eligible, key=lambda item: item[:2])[:5]
    if not shortlisted:
        return None
    quote_query = urlencode({"instrument_key": ",".join(item[3] for item in shortlisted)})
    quotes = {row["instrument_token"]: row for row in up.request("/v2/market-quote/quotes?" + quote_query).values()}
    for _, spread, row, key, contract, data in shortlisted:
        last = int(quotes.get(key, {}).get("last_trade_time") or 0) / 1000
        if not 0 <= market.now_ist().timestamp() - last <= 45:
            continue
        result = levels(symbol, data["bid_price"], data["ask_price"], contract["lot_size"],
                        contract["tick_size"] / 100, now.date(), strategy)
        if result:
            return {"strike": row["strike_price"], "type": "CE" if side == "call" else "PE",
                    "expiry": expiry, "instrument": key, "lot_size": contract["lot_size"],
                    "tick": contract["tick_size"] / 100,
                    "bid": data["bid_price"], "ask": data["ask_price"],
                    "spread_pct": round(spread * 100, 2), "oi": data["oi"], "volume": data["volume"], **result}
    return None


def scan(symbol, now, strategy="opening-range", bars=None):
    result = {"symbol": symbol, "source": SOURCE, "as_of": now.isoformat(), "status": "no_setup",
              "bias": "Neutral", "setup": None, "refresh_seconds": REFRESH}
    if not market.is_open():
        return {**result, "status": "closed", "note": "Waiting for the next market session."}
    if now.time() >= session_time(15, 0):
        return {**result, "note": "New intraday entries end at 15:00 IST. Paper plans close by 15:20 IST."}
    if bars is None:
        bars = up.candles(symbol, "5m", 7).tz_convert(market.IST)
    if strategy == "dow-pullback":
        structure = dow_structure(bars, now)
        if structure[0] == "Neutral":
            return {**result, "note": "Waiting for confirmed five-minute Dow structure."}
        minutes = up.candles(symbol, "1m", 0).tz_convert(market.IST)
        bias, reason, indicators = dow_pullback(minutes, pd.Timestamp(now), structure)
    else:
        bias, reason, indicators = direction(bars, now, strategy)
    result.update(bias=bias, note=reason, indicators=indicators)
    if bias == "Neutral":
        return result
    setup = option_setup(symbol, bias, now, strategy)
    if not setup:
        return {**result, "note": reason + " No near-the-money strike passed the spread, depth, and quote-freshness checks."}
    return {**result, "status": "setup", "setup": setup, "signal_bar": indicators["bar_at"]}


def option_setup(symbol, bias, now, strategy="opening-range"):
    key = up.instrument(symbol)
    params = {"instrument_key": key}
    active = up.request("/v2/option/contract?" + urlencode(params))
    # Skip same-day expiry and take the first listed contract date after today.
    expiries = sorted({row["expiry"] for row in active if row["expiry"] > now.date().isoformat()})
    if not expiries:
        return None
    expiry = expiries[0]
    rows = up.request("/v2/option/chain?" + urlencode({**params, "expiry_date": expiry}))
    return choose(symbol, bias, {row["instrument_key"]: row for row in active if row["expiry"] == expiry},
                  expiry, rows, now, strategy)


def snapshot(symbol, strategy="opening-range"):
    if symbol not in SYMBOLS or strategy not in STRATEGIES:
        raise ValueError("Select NIFTY or SENSEX and a valid setup.")
    now = market.now_ist()
    if not market.is_open():
        return scan(symbol, now, strategy)
    with UPDATES:
        result = RESULTS.get((symbol, strategy))
        if result and (now - result[0]).total_seconds() <= 2 * REFRESH:
            return result[1]
    return {"symbol": symbol, "source": SOURCE, "status": "waiting", "bias": "Neutral", "setup": None,
            "note": "Waiting for a fresh Upstox scan.", "refresh_seconds": REFRESH}


def wait_for_update(revision, timeout=5):
    with UPDATES:
        UPDATES.wait_for(lambda: REVISION != revision, timeout=timeout)
        return REVISION


def publish(symbol, strategy, now, result):
    global REVISION
    with UPDATES:
        RESULTS[symbol, strategy] = (now, result)
        REVISION += 1
        UPDATES.notify_all()


def run():
    while True:
        if market.is_open():
            for symbol in SYMBOLS:
                now = market.now_ist()
                try:
                    bars = up.candles(symbol, "5m", 7).tz_convert(market.IST)
                except (OSError, ValueError, KeyError, TypeError, urllib3.exceptions.HTTPError):
                    bars = None
                for strategy in STRATEGIES:
                    try:
                        if bars is None:
                            raise OSError("Index candles unavailable")
                        result = scan(symbol, now, strategy, bars)
                    except (OSError, ValueError, KeyError, TypeError, urllib3.exceptions.HTTPError):
                        result = {"symbol": symbol, "source": SOURCE, "status": "unavailable", "bias": "Neutral",
                                  "setup": None, "as_of": now.isoformat(), "note": "Fresh Upstox inputs are unavailable.",
                                  "refresh_seconds": REFRESH}
                    result["strategy"] = strategy
                    publish(symbol, strategy, now, result)
                    try:
                        with (market.DATA / f"intraday-setups-{now.date()}.jsonl").open("a") as file:
                            file.write(json.dumps(result, allow_nan=False) + "\n")
                    except OSError:
                        pass
        time.sleep(REFRESH)
