"""Matched Sector Map swing-plan exits on cached NSE daily bars."""
import json
from collections import Counter
from datetime import timedelta
from pathlib import Path
from statistics import mean

import numpy as np
import pandas as pd

from sx import market
from . import bars, swing
from .swing_exit_test import POSITION_BUDGET, STARTING_CAPITAL, portfolio, trade_record

EXIT_SESSIONS = (5, 10)
HOLDOUT_ENTRY_SESSIONS = 30
# Earliest entry in the previous VCP sizing holdout.
PRIOR_VCP_HOLDOUT_START = "2022-05-24"
REPORT = Path(__file__).resolve().parents[1] / "web" / "sector-swing-backtest.json"


def sample(nifty, cutoff, *, entry_window=None):
    nifty = nifty.loc[nifty.index <= cutoff]
    sessions = [day.isoformat() for day in nifty.index]
    session_index = {day: index for index, day in enumerate(sessions)}
    trades = {cap: [] for cap in EXIT_SESSIONS}
    counts = Counter()
    symbols = set()
    covered = eligible = 0

    for path in sorted((bars.ROOT / "1d").glob("*.pkl")):
        symbol = path.stem
        if symbol in swing.SKIP:
            continue
        data = bars.load(symbol, "1d")
        if data is None:
            continue
        if entry_window:
            if data.empty or data.index[0].date().isoformat() >= entry_window[0]:
                continue
            eligible += 1
            extra = bars.ROOT / "vcp_holdout" / path.name
            if extra.exists():
                data = pd.concat([pd.read_pickle(extra), data])
        data = data[(data.volume > 0) & ~data.index.duplicated(keep="last")].sort_index()
        data = data[data.index.date <= cutoff]
        if len(data) < 260:
            continue
        dates = [stamp.date().isoformat() for stamp in data.index]
        if entry_window and sum(day < entry_window[0] for day in dates) < 252:
            continue
        covered += 1
        features = swing.features(data, nifty)
        signals, stops = swing.s_vcp(features)
        for signal in np.flatnonzero(signals & features["mkt_up"]):
            if signal < 220:
                continue
            first = signal + 1
            if entry_window and (first >= len(dates) or not entry_window[0] <= dates[first] <= entry_window[1]):
                continue
            last = first + max(EXIT_SESSIONS)
            calendar_position = session_index.get(dates[signal])
            if (calendar_position is None or last > len(dates)
                    or dates[first:last] != sessions[calendar_position + 1:calendar_position + 1 + max(EXIT_SESSIONS)]):
                counts["incomplete"] += 1
                continue

            raw_close, raw_stop = features["c"][signal], stops[signal]
            if not np.isfinite(raw_close) or not np.isfinite(raw_stop):
                continue
            reference = round(float(raw_close), 2)
            stop = round(float(raw_stop), 2)
            target = round(float(raw_close + 3 * (raw_close - raw_stop)), 2)
            if not 0 < stop < reference < target:
                counts["invalid_levels"] += 1
                continue
            entry_cap = (round(target * 100) + 2 * round(stop * 100)) // 3 / 100
            entry = features["o"][first]
            if entry_cap < reference or not np.isfinite(entry):
                counts["invalid_levels"] += 1
                continue
            if entry <= stop:
                counts["open_at_or_below_stop"] += 1
                continue
            if entry > entry_cap:
                counts["open_above_cap"] += 1
                continue

            symbols.add(symbol)
            for cap in EXIT_SESSIONS:
                last_day, price = swing.follow(features, first, stop, "rr3_40", max_days=cap, target=target)
                trades[cap].append(trade_record(symbol, dates, features, first, entry, (), last_day, price))

    if not trades[5]:
        raise RuntimeError("No matched Sector Map swing entries in the cached daily bars.")
    first_entry = min(row.entry_date for row in trades[5])
    last_entry = max(row.entry_date for row in trades[5])
    last_exit = max(row.exit_date for cohort in trades.values() for row in cohort)
    start, end, mark_end = (*entry_window, cutoff.isoformat()) if entry_window else (first_entry, last_entry, last_exit)
    sample_sessions = [day for day in sessions if start <= day <= mark_end]
    results = []
    for cap, cohort in trades.items():
        result = portfolio(cohort, sample_sessions)
        results.append({
            "sessions": cap,
            **{key: result[key] for key in ("net_pnl", "net_pct", "max_drawdown_pct",
                                            "filled", "blocked_cash", "blocked_symbol")},
            "mean_trade_net_pct": 100 * mean(row.exit_price / row.entry_price - 1 - swing.COST for row in cohort),
        })
    report = {
        "first_entry": first_entry, "last_entry": last_entry, "last_exit": last_exit,
        "symbols": len(symbols), "matched_entries": len(trades[5]), "excluded": dict(counts),
        "starting_capital": STARTING_CAPITAL, "position_budget": POSITION_BUDGET,
        "round_trip_cost_pct": round(100 * swing.COST, 6), "results": results,
    }
    if entry_window:
        report.update(window_start=start, window_end=end, mark_end=mark_end,
                      entry_sessions=HOLDOUT_ENTRY_SESSIONS, covered_symbols=covered, eligible_symbols=eligible)
    return report


def run():
    # Exclude today's candle even if it is present in the cache.
    cutoff = market.now_ist().date() - timedelta(days=1)
    nifty = swing.nifty_table().sort_index()
    report = sample(nifty, cutoff)
    boundary = min(PRIOR_VCP_HOLDOUT_START, report["first_entry"])
    length = HOLDOUT_ENTRY_SESSIONS + max(EXIT_SESSIONS) - 1
    archive = bars.ROOT / "vcp_holdout" / "NIFTY.pkl"
    if not archive.exists():
        raise FileNotFoundError("Older NIFTY closes are required to warm up the holdout trend filter.")
    index_bars = pd.concat([pd.read_pickle(archive), bars.load("NIFTY", "1d")])
    index_bars = index_bars[~index_bars.index.duplicated(keep="last")].sort_index()
    holdout_nifty = swing.nifty_table(index_bars)
    reserved = holdout_nifty[[day.isoformat() < boundary for day in holdout_nifty.index]].index[-length:]
    if len(reserved) != length:
        raise RuntimeError("Not enough NSE sessions for an independent swing holdout.")
    window = (reserved[0].isoformat(), reserved[HOLDOUT_ENTRY_SESSIONS - 1].isoformat())
    if pd.isna(holdout_nifty.loc[reserved[0], "sma200"]):
        raise RuntimeError("The 200-session NIFTY trend filter has insufficient warmup.")
    report["holdout"] = sample(holdout_nifty, reserved[-1], entry_window=window)
    temp = REPORT.with_suffix(".tmp")
    temp.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    temp.replace(REPORT)
    return report


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
