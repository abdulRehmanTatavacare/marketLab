"""Replay Sector Map's weekly, monthly and three-month breakout plans."""
import json
from collections import Counter
from pathlib import Path
from statistics import median

import numpy as np
import pandas as pd

from sx import market
from . import bars, swing
from .swing_exit_test import POSITION_BUDGET, STARTING_CAPITAL, portfolio, trade_record

# Lookback, stop window, session limit. Match breakoutHorizons in sector.html.
HORIZONS = ((5, 5, 5), (21, 10, 21), (63, 20, 63))
REPORT = Path(__file__).resolve().parents[1] / "web" / "sector-momentum-backtest.json"


def replay(dates, cutoff, start, end, horizons, *, archive=None, trend_dates=None):
    last_hold = max(hold for _, _, hold in horizons)
    first_signal = dates[dates.index(start) - 1]
    session_index = {day: i for i, day in enumerate(dates)}
    trades = {hold: [] for _, _, hold in horizons}
    outcomes = {hold: {} for _, _, hold in horizons}
    skips = {hold: Counter() for _, _, hold in horizons}
    universe_size = 0

    for path in sorted((bars.ROOT / "1d").glob("*.pkl")):
        symbol = path.stem
        if symbol in swing.SKIP:
            continue
        data = bars.load(symbol, "1d")
        if data is None:
            continue
        if archive is not None:
            previous = archive / path.name
            if previous.exists():
                data = pd.concat([pd.read_pickle(previous), data])
        valid = data[["open", "high", "low", "close", "volume"]].apply(np.isfinite).all(axis=1)
        data = data[valid & (data.volume > 0) & (data.low > 0) & (data.low <= data.close)
                    & (data.close <= data.high) & (data.index.date < cutoff)]
        data = data.loc[~data.index.duplicated(keep="last")].sort_index()
        if len(data) < 64:
            continue
        sessions = [stamp.date().isoformat() for stamp in data.index]
        if archive is not None and (sum(day < start for day in sessions) < 64 or sessions[-1] < start):
            continue
        universe_size += 1
        features = {key[0]: data[key].to_numpy(dtype=float) for key in ("open", "high", "low", "close")}
        features.update(atr=None, n=len(data))
        trend = data.close > data.close.rolling(50).mean()
        volume = data.volume >= 1.3 * data.volume.shift(1).rolling(20).mean()
        for lookback, stop_window, hold in horizons:
            highs = data.high.shift(1).rolling(lookback).max()
            lows = data.low.shift(1).rolling(stop_window).min()
            triggers = np.floor(highs * 100 + 1e-7) + 1
            signals = trend & volume & (data.close >= triggers / 100)
            for signal in np.flatnonzero(signals):
                first = signal + 1
                if signal < 63 or not first_signal <= sessions[signal] < end:
                    continue
                i = session_index.get(sessions[signal])
                if i is None or first + last_hold > len(data) or sessions[first:first + last_hold] != dates[i + 1:i + 1 + last_hold]:
                    skips[hold]["missing_followup"] += 1
                    continue
                trigger = int(triggers.iloc[signal])
                stop = int(np.floor(lows.iloc[signal] * 100 + 1e-7)) - 1
                if not 0 < stop < trigger:
                    continue
                target = trigger + 3 * (trigger - stop)
                cap = (target + 2 * stop) // 3
                entry = features["o"][first]
                if not trigger / 100 <= entry <= cap / 100:
                    skips[hold]["outside_entry_range"] += 1
                    continue
                if trend_dates is not None and sessions[signal] not in trend_dates:
                    skips[hold]["nifty_trend_block"] += 1
                    continue
                day, price = swing.follow(features, first, stop / 100, "rr3_40", max_days=hold, target=target / 100)
                trade = trade_record(symbol, sessions, features, first, entry, (), day, price)
                trades[hold].append(trade)
                reason = "target" if price >= target / 100 else "stop" if price <= stop / 100 else "time_exit"
                outcomes[hold][(trade.entry_date, symbol)] = (reason, int(day - first + 1))

    results = []
    for hold, cohort in trades.items():
        decisions = {}
        totals = portfolio(cohort, [day for day in dates if day >= start], audit=decisions)
        exits = {reason: {"count": 0, "net_pnl": 0.0} for reason in ("target", "stop", "time_exit")}
        hits = []
        for key, (reason, days) in outcomes[hold].items():
            decision = decisions[key]
            if decision["status"] != "filled":
                continue
            exits[reason]["count"] += 1
            exits[reason]["net_pnl"] += next(reversed(decision["marks"].values()))
            if reason == "target":
                hits.append(days)
        filled = totals["filled"]
        results.append({
            "sessions": hold,
            **{key: totals[key] for key in ("net_pct", "net_pnl", "max_drawdown_pct", "filled", "blocked_cash", "blocked_symbol")},
            "eligible_entries": len(cohort), "target_hits": len(hits),
            "target_hit_pct": 100 * len(hits) / filled if filled else None,
            "median_target_sessions": median(hits) if hits else None, "skipped": dict(skips[hold]),
            "exits": exits,
        })
    return {
        "first_entry_session": start, "last_entry_session": end, "last_mark": dates[-1],
        "covered_symbols": universe_size, "starting_capital": STARTING_CAPITAL, "position_budget": POSITION_BUDGET,
        "round_trip_cost_pct": round(100 * swing.COST, 6), "results": results,
    }
def run():
    cutoff = market.now_ist().date()
    dates = [day.isoformat() for day in sorted(swing.nifty_table().index) if day < cutoff]
    last_hold = max(hold for _, _, hold in HORIZONS)
    report = replay(dates, cutoff, dates[64], dates[-last_hold], HORIZONS)

    # Choose the last 30 entry sessions whose complete 63-session follow-up
    # ends before the first possible entry of the published comparison.
    archive = bars.ROOT / "vcp_holdout"
    index_path = archive / "NIFTY.pkl"
    if not index_path.exists():
        raise FileNotFoundError("The older NIFTY daily cache is required for the holdout.")
    index = pd.concat([pd.read_pickle(index_path), bars.load("NIFTY", "1d")]).sort_index()
    index = index.loc[~index.index.duplicated(keep="last")]
    boundary = dates[64]
    older = sorted({stamp.date().isoformat() for stamp in index.index if stamp.date().isoformat() < boundary})
    entry_count = 30
    frame_size = entry_count + last_hold - 1
    if len(older) < frame_size + 64:
        raise RuntimeError("Insufficient historical index dates for the holdout and breakout warm-up.")
    start, end = older[-frame_size], older[-last_hold]
    holdout = replay(older, pd.Timestamp(boundary).date(), start, end, HORIZONS[1:], archive=archive)
    holdout["entry_sessions"] = entry_count
    regime = swing.nifty_table(index)
    trend_dates = {day.isoformat() for day, row in regime.iterrows() if row["c"] > row["sma200"]}
    holdout["nifty_filter"] = replay(older, pd.Timestamp(boundary).date(), start, end, HORIZONS[1:],
                                     archive=archive, trend_dates=trend_dates)["results"]
    shorter_average = index.close.rolling(50).mean()
    shorter_trend = {stamp.date().isoformat() for stamp in index.index[index.close > shorter_average]}
    holdout["nifty_filter_50"] = replay(older, pd.Timestamp(boundary).date(), start, end, HORIZONS[1:],
                                        archive=archive, trend_dates=shorter_trend)["results"]
    report["holdout"] = holdout
    temp = REPORT.with_suffix(".tmp")
    temp.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    temp.replace(REPORT)
    return report


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
