"""One-lot, one-minute historical replay of the live intraday setup rules."""
import argparse
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta, time as wall_time
from functools import lru_cache
from threading import Lock
from urllib.error import HTTPError
from urllib.parse import quote, urlencode

import pandas as pd
from urllib3.exceptions import ProtocolError, ReadTimeoutError

from sx import market
from . import intraday_setups as rules
from . import upstox_market as up

OUTPUT = market.DATA / "intraday_setups_backtest.json"
DOW_OUTPUT = market.DATA / "intraday_setups_dow.json"
INDEX_TIME_ADX30 = market.DATA / "intraday_index_time_adx30.json"
INDEX_TIME_HOLDOUT = market.DATA / "intraday_index_time_holdout.json"
OPENING_RANGE_TIME_ADX = market.DATA / "intraday_opening_range_time_adx.json"
OPENING_RANGE_TIME_HOLDOUT = market.DATA / "intraday_opening_range_time_holdout.json"
OPENING_RANGE_MORNING = market.DATA / "intraday_opening_range_morning.json"
OPENING_RANGE_LENGTH_HOLDOUT = market.DATA / "intraday_opening_range_length_holdout.json"
OPENING_RANGE_LENGTHS = market.DATA / "intraday_opening_range_lengths.json"
OPENING_RANGE_RETEST = market.DATA / "intraday_opening_range_retest.json"
OPENING_RANGE_HOLDOUT = market.DATA / "intraday_opening_range_fresh_holdout.json"
DOW_TIME_OUTPUT = market.DATA / "intraday_setups_dow_time.json"
HOLDOUT = market.DATA / "intraday_setups_holdout.json"
WINDOWS = market.DATA / "intraday_setups_t2_windows.json"
REGIME = market.DATA / "intraday_setups_t2_regime.json"
ADX_SWEEP = market.DATA / "intraday_setups_t2_adx_sweep.json"
FRESH_ADX = market.DATA / "intraday_setups_t2_fresh_adx_holdout.json"
FRESH_ADX_THRESHOLDS = {"NIFTY": 25, "SENSEX": 20}
FRESH_TIME = market.DATA / "intraday_setups_t2_time_filter.json"
MORNING_ENTRY_END = wall_time(11, 30)
ADX_THRESHOLDS = (20, 25, 30)
ADX_PERIOD = 14
ADX_MINIMUM = 25
REGIME_BAR_MINUTES = 15
INITIAL = 500_000
TARGETS = ("T1", "T2", "T3")
ONE_MINUTE = pd.Timedelta(minutes=1)
REQUEST_LOCK = Lock()
LAST_REQUEST = 0.0


def request(path):
    global LAST_REQUEST
    attempts = rate_limits = 0
    while True:
        with REQUEST_LOCK:
            time.sleep(max(0, LAST_REQUEST + 0.25 - time.monotonic()))
            LAST_REQUEST = time.monotonic()
        try:
            return up.request(path)
        except HTTPError as error:
            if error.code == 429 and rate_limits < 8:
                rate_limits += 1
                retry_hint = error.headers.get("Retry-After", "")
                delay = max(30, int(retry_hint)) if retry_hint.isdecimal() else min(60, 20 * rate_limits)
                with REQUEST_LOCK:
                    LAST_REQUEST = max(LAST_REQUEST, time.monotonic() + delay)
                print(f"Upstox rate limit; retrying in {delay}s", flush=True)
            elif error.code in (500, 502, 503, 504) and attempts < 3:
                time.sleep(2 ** attempts)
                attempts += 1
            else:
                raise
        except (ProtocolError, ReadTimeoutError):
            if attempts >= 3:
                raise
            time.sleep(2 ** attempts)
            attempts += 1


@lru_cache(maxsize=512)
def option_minutes(key, expiry, start, end, expired):
    url = quote(key, safe="")
    prefix = (f"/v2/expired-instruments/historical-candle/{url}/1minute" if expired
              else f"/v3/historical-candle/{url}/minutes/1")
    last = date.fromisoformat(end)
    first = date.fromisoformat(start)
    columns = ["open", "high", "low", "close", "volume", "oi"]
    candles = []
    while first <= last:
        chunk_start = max(first, last - timedelta(days=26))
        path = f"{prefix}/{last}/{chunk_start}"
        try:
            candles.extend(request(path)["candles"])
        except HTTPError as error:
            raise RuntimeError(f"Option candles failed for {key}, {chunk_start} to {last}: HTTP {error.code}") from error
        last = chunk_start - timedelta(days=1)
    bars = pd.DataFrame([c[:7] for c in candles], columns=["timestamp", *columns])
    bars.index = pd.DatetimeIndex(pd.to_datetime(bars.pop("timestamp"), utc=True)).tz_convert(market.IST)
    return bars.loc[~bars.index.duplicated(keep="last")].sort_index()


def contracts(symbol, start, end):
    params = {"instrument_key": up.instrument(symbol)}
    suffix = urlencode(params)
    expired = request("/v2/expired-instruments/expiries?" + suffix)
    current = request("/v2/option/contract?" + suffix)
    dates = sorted({row["expiry"] for row in current} | set(expired))
    needed = [day for day in dates if start.isoformat() < day <= end.isoformat()]
    next_expiry = next((day for day in dates if day > end.isoformat()), None)
    if next_expiry is None:
        raise RuntimeError(f"No later {symbol} option expiry is available for {end}.")
    needed.append(next_expiry)
    chains = {}
    for expiry in needed:
        old = expiry in expired
        rows = (request("/v2/expired-instruments/option/contract?" + urlencode({**params, "expiry_date": expiry}))
                if old else [row for row in current if row["expiry"] == expiry])
        chains[expiry] = (old, rows)
    return chains


def candidate(rows, old, expiry, start, end, bias, spot, signal_time):
    side = "CE" if bias == "Bullish" else "PE"
    choices = sorted(
        (row for row in rows if row["instrument_type"] == side and abs(row["strike_price"] - spot) / spot <= .01),
        key=lambda row: (abs(row["strike_price"] - spot), row["strike_price"]),
    )[:5]
    for contract in choices:
        if not contract.get("lot_size") or not contract.get("tick_size"):
            continue
        bars = option_minutes(contract["instrument_key"], expiry, start, end, old)
        stamp = signal_time - ONE_MINUTE
        if stamp not in bars.index:
            continue
        prior = bars.loc[stamp]
        if prior["close"] > 0 and prior["volume"] > 0 and prior["oi"] > 0:
            return contract, bars, float(prior["close"])
    return None


def trade(symbol, signal, contract, bars, reference, target_index, strategy="opening-range", *, exit_time=None, strict_minutes=False):
    day = signal.date()
    lot, tick = int(contract["lot_size"]), float(contract["tick_size"]) / 100
    levels = rules.levels(symbol, reference, reference, lot, tick, day, strategy)
    if not levels or signal not in bars.index:
        return None, "no_entry_candle"
    raw_entry = float(bars.at[signal, "open"])
    entry = round(raw_entry + rules.SLIPPAGE, 2)
    if raw_entry <= levels["stop"] or entry > levels["entry"]:
        return None, "entry_limit_missed"
    target = levels["targets"][target_index]["premium"]
    stop = levels["stop"]
    deadline = signal.replace(hour=exit_time.hour, minute=exit_time.minute) if exit_time else signal.replace(hour=15, minute=20)
    if strategy in ("dow", "dow-pullback"):
        deadline = min(deadline, signal + pd.Timedelta(minutes=rules.DOW_HOLD_MINUTES))
    path = bars.loc[signal:deadline if strict_minutes else signal.replace(hour=15, minute=29)]
    gap_minutes = 0
    previous = signal - ONE_MINUTE
    for stamp, bar in path.iterrows():
        gap_minutes += max(0, int((stamp - previous) / ONE_MINUTE) - 1)
        previous = stamp
        if strict_minutes and gap_minutes:
            return None, "missing_exit_candle"
        if stamp >= deadline:
            raw_exit, reason = float(bar.open), "Timed exit"
        elif bar.open <= stop:
            raw_exit, reason = float(bar.open), "Stop at open"
        elif bar.low <= stop:
            raw_exit, reason = stop, "Stop"
        elif bar.high >= target:
            raw_exit, reason = target, "Target"
        else:
            continue
        break
    else:
        return None, "missing_exit_candle"
    exit_fill = round(max(tick, raw_exit - rules.SLIPPAGE), 2)
    charges = rules.fees(symbol, entry, lot, day, "buy") + rules.fees(symbol, exit_fill, lot, day, "sell")
    return {
        "date": day.isoformat(), "entry_at": signal.isoformat(), "exit_at": stamp.isoformat(),
        "contract": contract["trading_symbol"], "strike": contract["strike_price"], "expiry": contract["expiry"],
        "lot_size": lot, "entry": entry, "exit": exit_fill, "stop": stop, "target": target, "reason": reason,
        "fees": round(charges, 2), "slippage": round(((entry - raw_entry) + (raw_exit - exit_fill)) * lot, 2),
        "net": round((exit_fill - entry) * lot - charges, 2), "missing_option_minutes_while_open": gap_minutes,
    }, None


def wilder(values, period):
    values = values.dropna()
    if len(values) < period:
        return values.iloc[:0]
    seeded = values.iloc[period - 1:].copy()
    seeded.iloc[0] = values.iloc[:period].mean()
    return seeded.ewm(alpha=1 / period, adjust=False).mean()


def trend_regime(bars, minimum=ADX_MINIMUM):
    """ADX and directional movement become available when each 15-minute candle closes."""
    regular = bars[(bars.index.time >= wall_time(9, 15)) & (bars.index.time < wall_time(15, 30))]
    grouped = regular.resample(f"{REGIME_BAR_MINUTES}min", closed="left", label="right")
    series = grouped.agg({"high": "max", "low": "min", "close": "last"})
    series = series.loc[grouped["close"].count() == 3]
    up_move, down_move = series["high"].diff(), -series["low"].diff()
    plus = up_move.where((up_move > down_move) & (up_move > 0), 0)
    minus = down_move.where((down_move > up_move) & (down_move > 0), 0)
    previous = series["close"].shift()
    true_range = pd.concat([series["high"] - series["low"],
                           (series["high"] - previous).abs(),
                           (series["low"] - previous).abs()], axis=1).max(axis=1)
    atr = wilder(true_range.iloc[1:], ADX_PERIOD)
    plus_di = 100 * wilder(plus.iloc[1:], ADX_PERIOD) / atr
    minus_di = 100 * wilder(minus.iloc[1:], ADX_PERIOD) / atr
    denominator = plus_di + minus_di
    dx = (100 * (plus_di - minus_di).abs() / denominator).where(denominator != 0, 0)
    adx = wilder(dx, ADX_PERIOD).reindex(series.index)
    direction = (plus_di - minus_di).reindex(series.index)
    regime = pd.Series("Neutral", index=series.index)
    regime.loc[(adx >= minimum) & (direction > 0)] = "Bullish"
    regime.loc[(adx >= minimum) & (direction < 0)] = "Bearish"
    return regime


def replay(symbol, bars, dates, chains, targets=TARGETS, adx_minimum=None, verified_flat=(), entry_end=wall_time(15), *, timeline=None, strategy="opening-range", minute_bars=None, opening_minutes=15, entry_start=wall_time(9, 35)):
    start = dates[0].isoformat()
    end = dates[-1].isoformat()
    execution = "opening-range" if strategy == "opening-range-retest" else strategy
    all_trades = {target: [] for target in targets}
    counters = {target: Counter() for target in targets}
    days = set(bars.index.date)
    session_summary = []
    expiries = list(chains)
    expiry_starts = dict(zip(expiries, [start, *expiries[:-1]]))
    regime = trend_regime(bars, adx_minimum) if adx_minimum is not None else None
    if regime is not None:
        signal_times = bars.index + pd.Timedelta(minutes=5)
        regime = regime.reindex(signal_times, method="ffill", tolerance=pd.Timedelta(minutes=14))
    for day in dates:
        if day not in days and day.isoformat() in verified_flat:
            session_summary.append({"date": day.isoformat(), "verified_flat_from_baseline": True})
            continue
        if day not in days:
            raise ValueError(f"{symbol} underlying candles missing for {day}")
        session = bars[bars.index.date == day]
        scans = session.index + pd.Timedelta(minutes=5)
        structure = {}
        if strategy == "dow-pullback":
            if minute_bars is None:
                raise ValueError("Dow pullback requires one-minute index candles.")
            structure = {stamp: rules.dow_structure(session, stamp) for stamp in scans}
            scans = minute_bars.index[minute_bars.index.date == day] + ONE_MINUTE
        expiry = next(key for key in chains if key > day.isoformat())
        old, rows = chains[expiry]
        next_entry = {target: None for target in targets}
        counts = Counter()
        for signal in scans:
            if not entry_start <= signal.time() < entry_end:
                continue
            eligible = [target for target in targets if next_entry[target] is None or signal >= next_entry[target]]
            if not eligible and timeline is None:
                continue
            if strategy == "dow-pullback":
                bias, note, indicators = rules.dow_pullback(
                    minute_bars, signal, structure.get(signal.floor("5min"), ("Neutral", {})))
            elif strategy == "opening-range-retest":
                bias, note, indicators = rules.opening_range_retest(bars, signal)
            elif strategy == "opening-range":
                bias, note, indicators = rules.trend(bars, signal, opening_minutes=opening_minutes)
            else:
                bias, note, indicators = rules.direction(bars, signal, strategy)
            frame = {"at": signal.isoformat(), "bias": bias, "note": note, "close": indicators.get("close")}
            if timeline is not None:
                timeline.append(frame)
            if not eligible:
                frame["decision"] = "Position open or waiting for exit data"
                continue
            if bias == "Neutral":
                continue
            counts["directional_scans"] += 1
            if regime is not None and regime.loc[signal] != bias:
                counts["regime_blocked_scans"] += 1
                continue
            choice = candidate(rows, old, expiry, expiry_starts[expiry], min(expiry, end), bias, indicators["close"], signal)
            if choice is None:
                frame["decision"] = "No qualifying option candle"
                counts["no_qualified_option"] += 1
                continue
            for target in eligible:
                target_index = TARGETS.index(target)
                result, reason = trade(symbol, signal, *choice, target_index, execution)
                if timeline is not None:
                    contract, _, reference = choice
                    levels = rules.levels(symbol, reference, reference, int(contract["lot_size"]),
                                          float(contract["tick_size"]) / 100, day, execution)
                    if levels:
                        frame["plan"] = {
                            "contract": contract["trading_symbol"], "lot_size": int(contract["lot_size"]),
                            **levels, "target": target,
                        }
                    frame["decision"] = {
                        None: "Entry filled", "entry_limit_missed": "Entry limit missed",
                        "no_entry_candle": "Entry candle or valid levels unavailable",
                        "missing_exit_candle": "Entry filled",
                    }[reason]
                    if reason == "missing_exit_candle":
                        frame["unresolved"] = True
                if result is None:
                    counters[target][reason] += 1
                    if reason == "missing_exit_candle":
                        next_entry[target] = signal.replace(hour=15, minute=30)
                    continue
                next_entry[target] = pd.Timestamp(result["exit_at"]) + ONE_MINUTE
                all_trades[target].append(result)
        session_summary.append({"date": day.isoformat(), "expiry": expiry, **counts})
    return {"sessions": session_summary, "targets": {
        target: summarize(dates, all_trades[target], counters[target]) for target in targets
    }}


def summarize(dates, trades, exclusions):
    daily, equity, peak, dd, dd_pct = [], INITIAL, INITIAL, 0, 0
    by_day = {}
    for trade in trades:
        by_day.setdefault(trade["date"], []).append(trade)
    for day in dates:
        day_trades = by_day.get(day.isoformat(), [])
        net = round(sum(t["net"] for t in day_trades), 2)
        equity = round(equity + net, 2)
        peak = max(peak, equity)
        dd, dd_pct = max(dd, peak - equity), max(dd_pct, (peak - equity) / peak * 100)
        daily.append({"date": day.isoformat(), "net": net, "equity": equity, "trades": len(day_trades)})
    return {"net": round(equity - INITIAL, 2), "max_drawdown": round(dd, 2),
            "max_drawdown_pct": round(dd_pct, 2), "closed_trades": len(trades), "daily": daily,
            "exclusions": dict(exclusions), "trades": trades}


def session_playback(symbol, target, selected=None, strategy="opening-range"):
    if symbol not in rules.SYMBOLS or target not in TARGETS or strategy not in rules.STRATEGIES:
        raise ValueError("Choose NIFTY or SENSEX and an exit target from T1 to T3.")
    now = market.now_ist()
    day = date.fromisoformat(selected) if selected else now.date()
    if day > now.date() or (selected and day == now.date() and now.time() < wall_time(15, 30)):
        raise ValueError("Choose a completed session.")
    cutoff = day if day != now.date() or now.time() >= wall_time(15, 30) else day - timedelta(days=1)
    # Refresh recent data as Upstox publishes the latest candles and contracts.
    cache_slot = int(time.monotonic() // 300) if cutoff >= now.date() - timedelta(days=3) else None
    return _session_playback(symbol, target, cutoff, bool(selected), cache_slot, strategy)


@lru_cache(maxsize=32)
def _session_playback(symbol, target, cutoff, exact, _cache_slot, strategy):
    bars = up.candles(symbol, "5m", 14, through=cutoff).tz_convert(market.IST)
    regular = bars[(bars.index.time >= wall_time(9, 15)) & (bars.index.time < wall_time(15, 30))]
    completed = regular[regular.index.time == wall_time(15, 25)]
    if exact and cutoff not in set(completed.index.date):
        raise ValueError(f"Upstox has no completed {symbol} session for {cutoff}.")
    if completed.empty:
        raise ValueError(f"No recent completed {symbol} session is available from Upstox.")
    day = cutoff if exact else completed.index[-1].date()
    expected = pd.date_range(f"{day} 09:15", periods=75, freq="5min", tz=market.IST)
    observed = regular.reindex(expected)
    frames = []
    minutes = up.candles(symbol, "1m", 0, through=day).tz_convert(market.IST) if strategy == "dow-pullback" else None
    result = replay(symbol, regular, [day], contracts(symbol, day, day), (target,), timeline=frames,
                    strategy=strategy, minute_bars=minutes)
    return {
        "date": day.isoformat(), "symbol": symbol, "target": target, "strategy": strategy,
        "frames": frames, "index_bars": [
            {"at": (stamp + pd.Timedelta(minutes=5)).isoformat(), "close": float(value)}
            for stamp, value in observed["close"].dropna().items()
        ],
        "missing_index_bars": int(observed["close"].isna().sum()),
        **result["targets"][target],
    }


def scheduled_sessions(cutoff, sessions, *, holidays=None):
    holidays = market.holidays() if holidays is None else holidays
    dates = []
    day = cutoff
    while len(dates) < sessions:
        if market.is_trading_day(day, holidays):
            dates.append(day)
        day -= timedelta(days=1)
    return list(reversed(dates))


def build_report(sessions=30, cutoff=None, targets=TARGETS, adx_minimum=None):
    now = market.now_ist()
    if cutoff is None:
        cutoff = now.date() if now.time() >= wall_time(15, 30) else now.date() - timedelta(days=1)
    dates = scheduled_sessions(cutoff, sessions)
    print(f"Replaying {len(dates)} sessions: {dates[0]} through {dates[-1]}", flush=True)

    def one_symbol(symbol):
        data = up.candles(symbol, "5m", (now.date() - dates[0]).days + 20).tz_convert(market.IST)
        result = replay(symbol, data, dates, contracts(symbol, dates[0], dates[-1]), targets, adx_minimum)
        print(symbol, {key: value["closed_trades"] for key, value in result["targets"].items()}, flush=True)
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(zip(rules.SYMBOLS, pool.map(one_symbol, rules.SYMBOLS)))
    return {"start": dates[0].isoformat(), "end": dates[-1].isoformat(), "sessions": sessions,
              "initial_equity": INITIAL, "source": "Upstox historical index and options candles",
              "brokerage": rules.BROKERAGE, "slippage_per_side": rules.SLIPPAGE, "results": results}


def build_dow_report():
    def get_bars(symbol):
        return up.candles(symbol, "5m", 65).tz_convert(market.IST)

    candles = {symbol: get_bars(symbol) for symbol in rules.SYMBOLS}
    completed = set.intersection(*(set(bars.index[bars.index.time == wall_time(15, 25)].date)
                                   for bars in candles.values()))
    now = market.now_ist()
    calendar = market.holidays()
    dates = sorted(day for day in completed if market.is_trading_day(day, calendar)
                   and (day < now.date() or now.time() >= wall_time(15, 30)))[-30:]
    if len(dates) != 30:
        raise RuntimeError("Fewer than 30 common completed NIFTY and SENSEX sessions.")

    def one_symbol(symbol):
        bars = candles[symbol]
        chains = contracts(symbol, dates[0], dates[-1])
        minutes = up.candles(symbol, "1m", (now.date() - dates[0]).days, through=dates[-1]).tz_convert(market.IST)
        # Fetch exactly the same calendar span even when the latest completed session lags.
        result = {strategy: replay(symbol, bars, dates, chains, ("T1",), strategy=strategy,
                                   minute_bars=minutes)["targets"]["T1"]
                  for strategy in rules.STRATEGIES}
        print(symbol, {name: (row["closed_trades"], row["net"]) for name, row in result.items()}, flush=True)
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(zip(rules.SYMBOLS, pool.map(one_symbol, rules.SYMBOLS)))
    return {"start": dates[0].isoformat(), "end": dates[-1].isoformat(), "sessions": len(dates),
            "target": "T1", "results": results}


def save_report(report, output):
    temp = output.with_suffix(".tmp")
    temp.write_text(json.dumps(report, indent=2, allow_nan=False))
    temp.replace(output)
    print(output, flush=True)


def run(sessions=30, output=OUTPUT, cutoff=None, targets=TARGETS):
    save_report(build_report(sessions, cutoff, targets), output)


def run_opening_range_holdout(output=OPENING_RANGE_HOLDOUT):
    examined = []
    for path in (OUTPUT, DOW_OUTPUT, HOLDOUT, WINDOWS, REGIME, ADX_SWEEP, FRESH_ADX, FRESH_TIME):
        if path.is_file():
            report = json.loads(path.read_text())
            examined.extend(report.get("windows", [report]))
    if not examined:
        raise RuntimeError("No prior reports found to establish a fresh holdout.")
    before = min(date.fromisoformat(window["start"]) for window in examined)
    report = build_report(30, before - timedelta(days=1), ("T1",))
    save_report({**report, "before": before.isoformat()}, output)


def run_opening_range_length_holdout(output=OPENING_RANGE_LENGTH_HOLDOUT):
    selection = json.loads(OPENING_RANGE_LENGTHS.read_text())
    before = date.fromisoformat(selection["start"])
    selected = {"NIFTY": 10, "SENSEX": 5}
    variants = {symbol: {"15": {}, str(minutes): {"opening_minutes": minutes}}
                for symbol, minutes in selected.items()}
    save_report({**build_opening_holdout(before, variants), "selected": selected}, output)


def run_opening_range_time_holdout(output=OPENING_RANGE_TIME_HOLDOUT):
    previous = json.loads(OPENING_RANGE_MORNING.read_text())
    before = date.fromisoformat(previous["start"])
    variants = {
        "NIFTY": {"baseline": {}, "filtered": {"entry_end": MORNING_ENTRY_END}},
        "SENSEX": {"baseline": {}, "filtered": {"entry_start": MORNING_ENTRY_END}},
    }
    save_report(build_opening_holdout(before, variants), output)


def run_index_time_holdout(output=INDEX_TIME_HOLDOUT):
    before = date.fromisoformat(json.loads(OPENING_RANGE_TIME_ADX.read_text())["start"])
    variants = {
        "NIFTY": {"baseline": {}, "filtered": {"entry_end": MORNING_ENTRY_END, "adx_minimum": 25}},
        "SENSEX": {"baseline": {}, "filtered": {"entry_start": MORNING_ENTRY_END}},
    }
    save_report(build_opening_holdout(before, variants), output)


def run_index_time_adx30(output=INDEX_TIME_ADX30):
    saved = json.loads(INDEX_TIME_HOLDOUT.read_text())
    report = build_opening_holdout(date.fromisoformat(saved["before"]), {
        "NIFTY": {"adx30": {"entry_end": MORNING_ENTRY_END, "adx_minimum": 30}},
    })
    original = saved["results"]["NIFTY"]
    result = report["results"]["NIFTY"]["adx30"]
    dates = [row["date"] for row in result["daily"]]
    if any([row["date"] for row in original[key]["daily"]] != dates for key in ("baseline", "filtered")):
        raise ValueError("ADX 30 sessions do not match the saved NIFTY holdout.")
    original.update(adx30=result, diagnosis=holdout_diagnosis(original["filtered"]["trades"], MORNING_ENTRY_END))
    save_report(saved, output)


def build_opening_holdout(before, variants):
    # Historical NSE closures from CMTR/65587 are absent from the current-year holiday feed.
    holidays = market.holidays() | {"2025-10-02", "2025-10-21", "2025-10-22", "2025-11-05", "2025-12-25"}
    dates = scheduled_sessions(before - timedelta(days=1), 30, holidays=holidays)
    start, end = dates[0], dates[-1]
    print(f"Opening-range holdout: {start} to {end}, before {before}", flush=True)

    def one_symbol(symbol):
        bars = up.candles(symbol, "5m", (end - start).days + 20, through=end).tz_convert(market.IST)
        opening = pd.DatetimeIndex([pd.Timestamp(f"{day} 09:{minute}", tz=market.IST)
                                    for day in dates for minute in (15, 20, 25)])
        if len(opening.difference(bars.index)):
            raise ValueError(f"{symbol} opening candles are missing in the holdout.")
        chains = contracts(symbol, start, end)
        results = {}
        for name, options in variants[symbol].items():
            test = replay(symbol, bars, dates, chains, ("T1",), **options)["targets"]["T1"]
            print(symbol, name, test["closed_trades"], test["net"], test["max_drawdown"], flush=True)
            results[name] = test
        return results

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(zip(variants, pool.map(one_symbol, variants)))
    return {
        "start": start.isoformat(), "end": end.isoformat(), "before": before.isoformat(),
        "sessions": len(dates), "target": "T1", "results": results,
        "initial_equity": INITIAL, "brokerage": rules.BROKERAGE, "slippage_per_side": rules.SLIPPAGE,
        "source": "Upstox historical index and options candles",
    }


def run_opening_range_variants(output, variants):
    holdout = json.loads(OPENING_RANGE_HOLDOUT.read_text())
    start, end = (date.fromisoformat(holdout[key]) for key in ("start", "end"))
    dates = [date.fromisoformat(row["date"])
             for row in holdout["results"]["NIFTY"]["targets"]["T1"]["daily"]]
    print(f"Opening-range {', '.join(variants)}: {start} to {end}, {len(dates)} matched sessions", flush=True)

    def one_symbol(symbol):
        baseline = holdout["results"][symbol]["targets"]["T1"]
        if [row["date"] for row in baseline["daily"]] != [day.isoformat() for day in dates]:
            raise ValueError(f"{symbol} baseline sessions do not match the holdout.")
        bars = up.candles(symbol, "5m", (end - start).days + 20, through=end).tz_convert(market.IST)
        chains = contracts(symbol, start, end)
        results = {"baseline": baseline}
        for name, options in variants.items():
            test = replay(symbol, bars, dates, chains, ("T1",), **options)["targets"]["T1"]
            print(symbol, name, test["closed_trades"], test["net"], test["max_drawdown"], flush=True)
            results[name] = test
        return results

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(zip(rules.SYMBOLS, pool.map(one_symbol, rules.SYMBOLS)))
    save_report({**holdout, "results": results}, output)


def run_earlier_windows(count, output=WINDOWS):
    holdout_start = date.fromisoformat(json.loads(HOLDOUT.read_text())["start"])
    cutoff = holdout_start - timedelta(days=1)
    windows = []
    for _ in range(count):
        report = build_report(30, cutoff, ("T2",))
        windows.append(report)
        cutoff = date.fromisoformat(report["start"]) - timedelta(days=1)
    save_report({"windows": list(reversed(windows))}, output)


def run_regime_comparison(output=REGIME):
    baselines = json.loads(WINDOWS.read_text())["windows"]
    baselines += [json.loads(path.read_text()) for path in (HOLDOUT, OUTPUT)]
    results = []
    for baseline in baselines:
        filtered = build_report(baseline["sessions"], date.fromisoformat(baseline["end"]), ("T2",), adx_minimum=ADX_MINIMUM)
        if (filtered["start"], filtered["end"]) != (baseline["start"], baseline["end"]):
            raise ValueError("The filtered replay dates must match the existing baseline.")
        filtered["baseline"] = {
            symbol: {key: result["targets"]["T2"][key] for key in
                     ("net", "max_drawdown", "max_drawdown_pct", "closed_trades")}
            for symbol, result in baseline["results"].items()
        }
        results.append(filtered)
    save_report({
        "filter": {"indicator": "Wilder ADX and directional movement", "period": ADX_PERIOD,
                   "minimum_adx": ADX_MINIMUM, "bar_minutes": REGIME_BAR_MINUTES,
                   "require_direction_match": True},
        "windows": results,
    }, output)


def run_adx_sweep(output=ADX_SWEEP):
    baselines = json.loads(WINDOWS.read_text())["windows"]
    baselines += [json.loads(path.read_text()) for path in (HOLDOUT, OUTPUT)]
    today = market.now_ist().date()
    checkpoint = output.with_suffix(".partial.json")
    progress = json.loads(checkpoint.read_text()) if checkpoint.is_file() else []
    completed = {(window["start"], window["end"]): window for window in progress}
    previous_adx = json.loads(REGIME.read_text()) if REGIME.is_file() else {}
    previous_25 = {(window["start"], window["end"]): window for window in previous_adx.get("windows", [])}
    windows = []
    for baseline in baselines:
        period = (baseline["start"], baseline["end"])
        if period in completed:
            windows.append(completed[period])
            continue
        start, end = (date.fromisoformat(baseline[key]) for key in ("start", "end"))
        dates = [start + timedelta(days=i) for i in range((end - start).days + 1)
                 if market.is_trading_day(start + timedelta(days=i))]
        expected = [day["date"] for day in baseline["results"]["NIFTY"]["targets"]["T2"]["daily"]]
        if [day.isoformat() for day in dates] != expected:
            raise ValueError("ADX sweep dates must match the saved baseline sessions.")
        print(f"ADX sweep: {start} through {end}", flush=True)

        def one_symbol(symbol):
            bars = up.candles(symbol, "5m", (today - start).days + 20).tz_convert(market.IST)
            chains = contracts(symbol, start, end)
            baseline_result = baseline["results"][symbol]
            flat_days = {row["date"] for row in baseline_result["targets"]["T2"]["daily"] if row["trades"] == 0}
            # With no option candidate in an unfiltered flat session, adding an ADX gate cannot produce a fill.
            verified_flat = {
                row["date"] for row in baseline_result["sessions"]
                if row["date"] in flat_days and row.get("directional_scans", 0) == row.get("no_qualified_option", 0)
            }
            values = {}
            for threshold in ADX_THRESHOLDS:
                previous = previous_25.get(period) if threshold == ADX_MINIMUM else None
                if previous:
                    values[str(threshold)] = previous["results"][symbol]
                else:
                    values[str(threshold)] = replay(symbol, bars, dates, chains, ("T2",), adx_minimum=threshold,
                                                    verified_flat=verified_flat)
            print(symbol, {key: value["targets"]["T2"]["closed_trades"] for key, value in values.items()}, flush=True)
            return values

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = dict(zip(rules.SYMBOLS, pool.map(one_symbol, rules.SYMBOLS)))
        windows.append({
            **{key: baseline[key] for key in ("start", "end", "sessions", "initial_equity",
                                                "source", "brokerage", "slippage_per_side")},
            "baseline": {symbol: {key: row["targets"]["T2"][key] for key in
                         ("net", "max_drawdown", "max_drawdown_pct", "closed_trades")}
                         for symbol, row in baseline["results"].items()},
            "results": results,
        })
        save_report(windows, checkpoint)
    save_report({
        "filter": {"indicator": "Wilder ADX and directional movement", "period": ADX_PERIOD,
                   "thresholds": ADX_THRESHOLDS, "bar_minutes": REGIME_BAR_MINUTES,
                   "require_direction_match": True},
        "windows": windows,
    }, output)
    checkpoint.unlink(missing_ok=True)


def run_fresh_adx_holdout(output=FRESH_ADX):
    tested = json.loads(ADX_SWEEP.read_text())["windows"]
    first_tested = min(date.fromisoformat(window["start"]) for window in tested)
    dates = []
    day = first_tested - timedelta(days=1)
    while len(dates) < 30:
        if market.is_trading_day(day):
            dates.append(day)
        day -= timedelta(days=1)
    dates.reverse()
    start, end = dates[0], dates[-1]
    print(f"Fresh 30-session ADX holdout: {start} through {end}", flush=True)
    days = (market.now_ist().date() - start).days + 20

    def one_symbol(symbol):
        bars = up.candles(symbol, "5m", days).tz_convert(market.IST)
        chains = contracts(symbol, start, end)
        threshold = FRESH_ADX_THRESHOLDS[symbol]
        baseline = replay(symbol, bars, dates, chains, ("T2",))
        filtered = replay(symbol, bars, dates, chains, ("T2",), adx_minimum=threshold)
        print(symbol, "T2", baseline["targets"]["T2"]["net"],
              f"ADX {threshold}", filtered["targets"]["T2"]["net"], flush=True)
        return {"threshold": threshold, "baseline": baseline, "filtered": filtered}

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(zip(rules.SYMBOLS, pool.map(one_symbol, rules.SYMBOLS)))
    save_report({
        "start": start.isoformat(), "end": end.isoformat(), "sessions": len(dates),
        "first_previously_tested": first_tested.isoformat(),
        "initial_equity": INITIAL, "brokerage": rules.BROKERAGE,
        "slippage_per_side": rules.SLIPPAGE, "source": "Upstox historical index and options candles",
        "filter": {"period": ADX_PERIOD, "bar_minutes": REGIME_BAR_MINUTES, "require_direction_match": True},
        "results": results,
    }, output)


def holdout_diagnosis(trades, cutoff):
    exits = {}
    time_buckets = {}
    for trade in trades:
        reason = "Stop" if trade["reason"].startswith("Stop") else trade["reason"]
        bucket = "morning" if pd.Timestamp(trade["entry_at"]).time() < cutoff else "later"
        for group, label in ((exits, reason), (time_buckets, bucket)):
            row = group.setdefault(label, {"trades": 0, "net": 0})
            row["trades"] += 1
            row["net"] = round(row["net"] + trade["net"], 2)
    cost = round(sum(trade["fees"] + trade["slippage"] for trade in trades), 2)
    net = round(sum(trade["net"] for trade in trades), 2)
    return {"exits": exits, "entries": time_buckets, "costs": cost, "before_costs": round(net + cost, 2)}


def run_dow_time_filter(output=DOW_TIME_OUTPUT):
    comparison = json.loads(DOW_OUTPUT.read_text())
    start, end = (date.fromisoformat(comparison[key]) for key in ("start", "end"))
    target = comparison["target"]
    dates = [date.fromisoformat(day["date"])
             for day in comparison["results"]["NIFTY"]["opening-range"]["daily"]]
    print(f"Dow pullback morning test: {start} to {end}, entries before {MORNING_ENTRY_END:%H:%M} IST",
          flush=True)

    def one_symbol(symbol):
        saved = comparison["results"][symbol]
        for strategy in ("opening-range", "dow-pullback"):
            if [day["date"] for day in saved[strategy]["daily"]] != [day.isoformat() for day in dates]:
                raise ValueError(f"{symbol} baseline sessions do not match the comparison window.")
        lookback = (end - start).days
        bars = up.candles(symbol, "5m", lookback, through=end).tz_convert(market.IST)
        minutes = up.candles(symbol, "1m", lookback, through=end).tz_convert(market.IST)
        if not set(dates).issubset(minutes.index.date):
            raise ValueError(f"{symbol} one-minute index candles are missing for at least one session.")
        morning = replay(symbol, bars, dates, contracts(symbol, start, end), (target,),
                         entry_end=MORNING_ENTRY_END, strategy="dow-pullback",
                         minute_bars=minutes)["targets"][target]
        original = saved["dow-pullback"]
        print(symbol, morning["closed_trades"], morning["net"], morning["max_drawdown"], flush=True)
        return {
            "baseline": saved["opening-range"], "unfiltered": original, "morning": morning,
            "diagnosis": holdout_diagnosis(original["trades"], MORNING_ENTRY_END),
        }

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(zip(rules.SYMBOLS, pool.map(one_symbol, rules.SYMBOLS)))
    save_report({**comparison, "results": results, "entry_window": {
        "start": "09:35", "end_exclusive": MORNING_ENTRY_END.strftime("%H:%M"), "timezone": "Asia/Kolkata",
    }}, output)


def run_opening_range_morning(output=OPENING_RANGE_MORNING):
    saved = json.loads(OPENING_RANGE_LENGTH_HOLDOUT.read_text())
    start, end = (date.fromisoformat(saved[key]) for key in ("start", "end"))
    dates = [row["date"] for row in saved["results"]["NIFTY"]["15"]["daily"]]
    sessions = [date.fromisoformat(day) for day in dates]

    def one_symbol(symbol):
        variants = saved["results"][symbol]
        if any([row["date"] for row in result["daily"]] != dates for result in variants.values()):
            raise ValueError(f"{symbol} saved sessions do not match the holdout.")
        bars = up.candles(symbol, "5m", (end - start).days + 20, through=end).tz_convert(market.IST)
        morning = replay(symbol, bars, sessions, contracts(symbol, start, end), ("T1",),
                         entry_end=MORNING_ENTRY_END)["targets"]["T1"]
        print(symbol, morning["closed_trades"], morning["net"], morning["max_drawdown"], flush=True)
        return {
            "baseline": variants["15"], "morning": morning,
            "diagnosis": {width: holdout_diagnosis(result["trades"], MORNING_ENTRY_END)
                          for width, result in variants.items()},
        }

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(zip(rules.SYMBOLS, pool.map(one_symbol, rules.SYMBOLS)))
    save_report({**saved, "results": results, "entry_start": "09:35",
                 "entry_end_exclusive": MORNING_ENTRY_END.strftime("%H:%M")}, output)


def run_opening_range_time_adx(output=OPENING_RANGE_TIME_ADX):
    saved = json.loads(OPENING_RANGE_TIME_HOLDOUT.read_text())
    variants = {
        "NIFTY": {"adx": {"adx_minimum": 25, "entry_end": MORNING_ENTRY_END}},
        "SENSEX": {"adx": {"adx_minimum": 20, "entry_start": MORNING_ENTRY_END}},
    }
    report = build_opening_holdout(date.fromisoformat(saved["before"]), variants)
    for symbol, results in report["results"].items():
        original = saved["results"][symbol]
        actual_dates = [row["date"] for row in results["adx"]["daily"]]
        if any([row["date"] for row in original[key]["daily"]] != actual_dates
               for key in ("baseline", "filtered")):
            raise ValueError(f"{symbol} ADX sessions do not match the saved time-filter holdout.")
        results.update(original, threshold=variants[symbol]["adx"]["adx_minimum"],
                       diagnosis=holdout_diagnosis(original["filtered"]["trades"], MORNING_ENTRY_END))
    save_report(report, output)


def run_fresh_time_filter(output=FRESH_TIME):
    holdout = json.loads(FRESH_ADX.read_text())
    start, end = (date.fromisoformat(holdout[key]) for key in ("start", "end"))
    days = (market.now_ist().date() - start).days + 20
    print(f"Morning T2 test: {start} through {end}; entries before {MORNING_ENTRY_END:%H:%M} IST", flush=True)

    def one_symbol(symbol):
        saved = holdout["results"][symbol]
        dates = [date.fromisoformat(day["date"]) for day in saved["baseline"]["targets"]["T2"]["daily"]]
        bars = up.candles(symbol, "5m", days).tz_convert(market.IST)
        chains = contracts(symbol, start, end)
        morning = replay(symbol, bars, dates, chains, ("T2",), entry_end=MORNING_ENTRY_END)
        combined = replay(symbol, bars, dates, chains, ("T2",), adx_minimum=saved["threshold"],
                          entry_end=MORNING_ENTRY_END)
        print(symbol, "morning", morning["targets"]["T2"]["net"],
              "morning + ADX", combined["targets"]["T2"]["net"], flush=True)
        return {
            **saved, "morning": morning, "combined": combined,
            "diagnosis": holdout_diagnosis(saved["filtered"]["targets"]["T2"]["trades"], MORNING_ENTRY_END),
        }

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(zip(rules.SYMBOLS, pool.map(one_symbol, rules.SYMBOLS)))
    save_report({**holdout, "entry_window": {"start": "09:35", "end_exclusive": "11:30", "timezone": "Asia/Kolkata"},
                 "results": results}, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index-time-adx30", action="store_true", help="Test ADX 30 on the saved NIFTY morning holdout.")
    parser.add_argument("--index-time-holdout", action="store_true", help="Test the selected time and ADX rules on an earlier holdout.")
    parser.add_argument("--opening-range-time-adx", action="store_true", help="Test ADX on the saved time-filter holdout.")
    parser.add_argument("--opening-range-time-holdout", action="store_true", help="Test fixed time filters on an earlier holdout.")
    parser.add_argument("--opening-range-morning", action="store_true", help="Replay morning entries on the shorter-range holdout.")
    parser.add_argument("--opening-range-length-holdout", action="store_true", help="Test fixed shorter ranges on 30 earlier sessions.")
    parser.add_argument("--opening-range-lengths", action="store_true", help="Compare 5-, 10- and 15-minute opening ranges.")
    parser.add_argument("--opening-range-retest", action="store_true", help="Test retests on the saved opening-range holdout.")
    parser.add_argument("--opening-range-holdout", action="store_true", help="Test T1 before all saved setup windows.")
    parser.add_argument("--dow-time", action="store_true", help="Test morning-only entries on the saved Dow comparison sessions.")
    parser.add_argument("--dow", action="store_true", help="Compare Dow momentum and opening range at T1.")
    parser.add_argument("--sessions", type=int, default=30)
    parser.add_argument("--output", type=type(OUTPUT))
    parser.add_argument("--holdout", action="store_true", help="Replay T2 before the first date in the saved main report")
    parser.add_argument("--earlier-windows", type=int, choices=range(1, 7),
                        help="Run additional 30-session T2 windows before the saved holdout")
    parser.add_argument("--regime-comparison", action="store_true", help="Replay T2 with the ADX filter in all five saved windows")
    parser.add_argument("--adx-sweep", action="store_true", help="Compare ADX 20, 25 and 30 on the five saved T2 windows")
    parser.add_argument("--fresh-adx-holdout", action="store_true", help="Test fixed NIFTY and SENSEX gates before all five ADX windows")
    parser.add_argument("--fresh-time-filter", action="store_true", help="Compare morning-only and ADX plus morning on the fresh holdout")
    args = parser.parse_args()
    if not 1 <= args.sessions <= 30:
        parser.error("sessions must be between 1 and 30")
    if sum(map(bool, (args.holdout, args.earlier_windows, args.regime_comparison, args.adx_sweep, args.fresh_adx_holdout, args.fresh_time_filter, args.dow, args.dow_time, args.opening_range_holdout, args.opening_range_retest, args.opening_range_lengths, args.opening_range_length_holdout, args.opening_range_morning, args.opening_range_time_holdout, args.opening_range_time_adx, args.index_time_holdout, args.index_time_adx30))) > 1:
        parser.error("Choose a single replay mode")
    if args.index_time_adx30:
        run_index_time_adx30(args.output or INDEX_TIME_ADX30)
    elif args.index_time_holdout:
        run_index_time_holdout(args.output or INDEX_TIME_HOLDOUT)
    elif args.opening_range_time_adx:
        run_opening_range_time_adx(args.output or OPENING_RANGE_TIME_ADX)
    elif args.opening_range_time_holdout:
        run_opening_range_time_holdout(args.output or OPENING_RANGE_TIME_HOLDOUT)
    elif args.opening_range_morning:
        run_opening_range_morning(args.output or OPENING_RANGE_MORNING)
    elif args.opening_range_length_holdout:
        run_opening_range_length_holdout(args.output or OPENING_RANGE_LENGTH_HOLDOUT)
    elif args.opening_range_lengths:
        run_opening_range_variants(args.output or OPENING_RANGE_LENGTHS,
                                   {f"{minutes}m": {"opening_minutes": minutes} for minutes in (5, 10)})
    elif args.opening_range_retest:
        run_opening_range_variants(args.output or OPENING_RANGE_RETEST,
                                   {"retest": {"strategy": "opening-range-retest"}})
    elif args.opening_range_holdout:
        run_opening_range_holdout(args.output or OPENING_RANGE_HOLDOUT)
    elif args.dow_time:
        run_dow_time_filter(args.output or DOW_TIME_OUTPUT)
    elif args.dow:
        save_report(build_dow_report(), args.output or DOW_OUTPUT)
    elif args.fresh_time_filter:
        run_fresh_time_filter(args.output or FRESH_TIME)
    elif args.fresh_adx_holdout:
        run_fresh_adx_holdout(args.output or FRESH_ADX)
    elif args.adx_sweep:
        run_adx_sweep(args.output or ADX_SWEEP)
    elif args.regime_comparison:
        run_regime_comparison(args.output or REGIME)
    elif args.earlier_windows:
        run_earlier_windows(args.earlier_windows, args.output or WINDOWS)
    elif args.holdout:
        main_start = date.fromisoformat(json.loads(OUTPUT.read_text())["start"])
        run(args.sessions, args.output or HOLDOUT, cutoff=main_start - timedelta(days=1), targets=("T2",))
    else:
        run(args.sessions, args.output or OUTPUT)
