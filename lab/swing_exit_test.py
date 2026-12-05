"""Matched 5-, 10- and 40-session caps across historical VCP signals."""
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from statistics import mean, median

import numpy as np
import pandas as pd

from . import bars, swing
from .personal_space import SWING_EXIT_REPORT

CAPS = (5, 10, 40)


STARTING_CAPITAL = 1_000_000
POSITION_BUDGET = 100_000
HOLDOUT_POSITION_BUDGETS = (50_000, 75_000)


@dataclass(frozen=True)
class Trade:
    symbol: str
    entry_date: str
    exit_date: str
    entry_price: float
    exit_price: float
    marks: dict
    quality: tuple[float, float, float]


def quality_key(trade):
    return (*trade.quality, trade.symbol)


def alphabetical_key(trade):
    return trade.symbol


def portfolio(trades, sessions, order=alphabetical_key, *, position_budget=POSITION_BUDGET, audit=None):
    entries = defaultdict(list)
    for trade in trades:
        entries[trade.entry_date].append(trade)

    cash = peak = STARTING_CAPITAL
    positions = {}
    counts = Counter()
    curve = []
    for date in sessions:
        # Entries are at the open. Daily bars do not establish when all exit
        # proceeds become available, so release proceeds after entries.
        for priority, trade in enumerate(sorted(entries[date], key=order), 1):
            if audit is not None:
                decision = {"priority": priority, "cash_at_entry": cash, "status": "filled"}
                audit[(date, trade.symbol)] = decision
            if trade.symbol in positions:
                counts["blocked_symbol"] += 1
                if audit is not None:
                    decision["status"] = "already_held"
                continue
            unit_cost = trade.entry_price * (1 + swing.COST)
            shares = int(position_budget // unit_cost)
            debit = shares * unit_cost
            if not shares or debit > cash:
                counts["blocked_cash"] += 1
                if audit is not None:
                    decision["status"] = "cash"
                continue
            cash -= debit
            positions[trade.symbol] = (trade, shares, trade.entry_price)
            counts["filled"] += 1
            if audit is not None:
                decision.update(shares=shares, exit_date=trade.exit_date, marks={})

        market_value = 0.0
        for symbol, (trade, shares, last_price) in list(positions.items()):
            if audit is not None:
                decision = audit[(trade.entry_date, symbol)]
                price = trade.exit_price if trade.exit_date == date else trade.marks.get(date, last_price)
                decision["marks"][date] = shares * (price - trade.entry_price * (1 + swing.COST))
            if trade.exit_date == date:
                cash += shares * trade.exit_price
                net = trade.exit_price / trade.entry_price - 1 - swing.COST
                counts["hits"] += .05 <= net <= .10
                del positions[symbol]
            else:
                mark = trade.marks.get(date, last_price)
                positions[symbol] = (trade, shares, mark)
                market_value += shares * mark

        equity = cash + market_value
        peak = max(peak, equity)
        curve.append({"date": date, "equity": round(equity, 2), "cash": round(cash, 2),
                      "open_positions": len(positions), "drawdown_pct": round(100 * (peak - equity) / peak, 6)})

    assert not positions
    assert len(trades) == counts["filled"] + counts["blocked_cash"] + counts["blocked_symbol"]
    return {
        "net_pnl": cash - STARTING_CAPITAL,
        "count": len(trades), "filled": counts["filled"], "blocked_cash": counts["blocked_cash"],
        "blocked_symbol": counts["blocked_symbol"], "net_pct": 100 * (cash / STARTING_CAPITAL - 1),
        "max_drawdown_pct": max(row["drawdown_pct"] for row in curve),
        "five_to_ten_count": counts["hits"],
        "five_to_ten_pct": 100 * counts["hits"] / counts["filled"] if counts["filled"] else None,
        "curve": curve,
    }


def candidates(data, nifty):
    f = swing.features(data, nifty)
    signals, stops = swing.s_vcp(f)
    for i in np.flatnonzero(signals):
        entry_day = i + 1
        if i < 220 or entry_day + max(CAPS) > len(data):
            continue
        stop, close = stops[i], f["c"][i]
        if not np.isfinite(stop) or not 0 < stop < close:
            continue
        entry = f["o"][entry_day]
        if not 0 < stop < entry or (entry - stop) / entry > .25:
            continue
        base_range = max(f["h"][i-10:i]) - min(f["l"][i-10:i])
        quality = (base_range / f["atr"][i], -f["v"][i] / f["vavg"][i],
                   -close / f["hh252"][i])
        yield f, entry_day, entry, stop, quality


def simulate_trade(symbol, dates, f, entry_day, entry, stop, quality, cap):
    day, exit_price = swing.follow(f, entry_day, stop, "rr3_40", max_days=cap)
    return trade_record(symbol, dates, f, entry_day, entry, quality, day, exit_price)


def trade_record(symbol, dates, f, entry_day, entry, quality, day, exit_price):
    marks = dict(zip(dates[entry_day:day], map(float, f["c"][entry_day:day])))
    return Trade(symbol, dates[entry_day], dates[day], float(entry), float(exit_price), marks, quality)


def drawdown_window(curve):
    peak_date, peak_value = None, STARTING_CAPITAL
    window = {"peak_date": None, "trough_date": None, "loss": 0.0}
    worst_pct = 0.0
    for point in curve:
        equity = point["equity"]
        if equity > peak_value:
            peak_date, peak_value = point["date"], equity
        loss = peak_value - equity
        pct = loss / peak_value
        if pct > worst_pct:
            worst_pct = pct
            window = {"peak_date": peak_date, "trough_date": point["date"], "loss": loss}
    return window


def marked_pnl(marks, date):
    if date is None:
        return 0.0
    return next((value for day, value in reversed(marks.items()) if day <= date), 0.0)


def audit_decision(decision, window):
    fields = {key: value for key, value in decision.items() if key != "marks"}
    marks = decision.get("marks", {})
    fields["net_pnl"] = next(reversed(marks.values()), 0.0)
    fields["drawdown_pnl"] = (marked_pnl(marks, window["trough_date"])
                              - marked_pnl(marks, window["peak_date"]))
    return fields


def holdout_attribution(trades, sessions):
    baseline_audit, ranked_audit = {}, {}
    baseline = portfolio(trades, sessions, audit=baseline_audit)
    ranked = portfolio(trades, sessions, quality_key, audit=ranked_audit)
    baseline_window = drawdown_window(baseline["curve"])
    ranked_window = drawdown_window(ranked["curve"])
    rows = []
    for date, symbol in sorted(baseline_audit):
        key = (date, symbol)
        a = audit_decision(baseline_audit[key], baseline_window)
        b = audit_decision(ranked_audit[key], ranked_window)
        rows.append({"entry_date": date, "symbol": symbol, "baseline": a, "ranked": b,
                     "pnl_delta": b["net_pnl"] - a["net_pnl"]})
    return {"baseline": baseline, "ranked": ranked, "attribution": {
        "baseline_drawdown": baseline_window, "ranked_drawdown": ranked_window,
        "signals": rows,
    }}


def holdout_sample(nifty, first_tested_entry):
    """Reserve 30 entry sessions and 39 follow-up sessions before prior tests."""
    sessions = sorted(day.isoformat() for day in nifty.index if day.isoformat() < first_tested_entry)
    sessions = sessions[-69:]
    if len(sessions) < 69:
        return None
    entry_sessions = set(sessions[:30])
    archive = bars.ROOT / "vcp_holdout"
    trades, covered, eligible = [], 0, 0
    for path in sorted((bars.ROOT / "1d").glob("*.pkl")):
        symbol = path.stem
        if symbol in swing.SKIP:
            continue
        data = bars.load(symbol, "1d")
        if data is None or data.empty or data.index[0].date().isoformat() >= sessions[0]:
            continue
        eligible += 1
        extra = archive / path.name
        if extra.exists():
            data = pd.concat([pd.read_pickle(extra), data])
        data = data[data.volume > 0]
        data = data[~data.index.duplicated(keep="last")].sort_index()
        data = data[data.index.date <= pd.Timestamp(sessions[-1]).date()]
        dates = [day.date().isoformat() for day in data.index]
        if sum(date < sessions[0] for date in dates) < 252:
            continue
        covered += 1
        for f, entry_day, entry, stop, quality in candidates(data, nifty):
            if dates[entry_day] in entry_sessions:
                trade = simulate_trade(symbol, dates, f, entry_day, entry, stop, quality, 40)
                trades.append(trade)
    if not trades:
        return None
    metadata = {
        "start": sessions[0], "end": sessions[29], "last_mark": sessions[-1],
        "entry_sessions": 30, "covered_symbols": covered, "eligible_symbols": eligible,
    }
    return metadata, trades, sessions


def fresh_holdout(nifty, first_tested_entry):
    sample = holdout_sample(nifty, first_tested_entry)
    if sample is None:
        return None
    metadata, trades, sessions = sample
    return {
        **metadata,
        **holdout_attribution(trades, sessions),
        "position_variants": [
            {
                "position_budget": budget,
                "baseline": portfolio(trades, sessions, position_budget=budget),
                "ranked": portfolio(trades, sessions, quality_key, position_budget=budget),
            }
            for budget in HOLDOUT_POSITION_BUDGETS
        ],
    }


def sizing_confirmation(nifty, previous_holdout):
    if previous_holdout is None:
        return None
    sample = holdout_sample(nifty, previous_holdout["start"])
    if sample is None:
        return None
    metadata, trades, sessions = sample
    return {
        **metadata,
        "runs": [
            {"position_budget": budget, **portfolio(trades, sessions, position_budget=budget)}
            for budget in (75_000, POSITION_BUDGET)
        ],
    }


def run():
    nifty = swing.nifty_table()
    returns = {cap: [] for cap in CAPS}
    periods = defaultdict(lambda: {cap: [] for cap in (10, 40)})
    dates, symbols = [], set()
    session_dates = {date.isoformat() for date in nifty.index}
    for path in sorted((bars.ROOT / "1d").glob("*.pkl")):
        symbol = path.stem
        if symbol in swing.SKIP:
            continue
        data = bars.load(symbol, "1d")
        if data is None:
            continue
        data = data[(data.volume > 0) & ~data.index.duplicated(keep="last")].sort_index()
        if len(data) < 260:
            continue
        trading_dates = [stamp.date().isoformat() for stamp in data.index]
        session_dates.update(trading_dates)
        for f, entry_day, entry, stop, quality in candidates(data, nifty):
            symbols.add(symbol)
            dates.append(trading_dates[entry_day])
            for cap in CAPS:
                day, exit_price = swing.follow(f, entry_day, stop, "rr3_40", max_days=cap)
                net = float(exit_price / entry - 1 - swing.COST)
                returns[cap].append((net, int(day - entry_day + 1)))
                if cap in (10, 40):
                    periods[dates[-1][:4]][cap].append(
                        trade_record(symbol, trading_dates, f, entry_day, entry, quality, day, exit_price))
    if not dates:
        raise RuntimeError("No matched swing setups in the cached equity history.")
    phases = []
    for cap, samples in returns.items():
        net, held = zip(*samples)
        hits = sum(int(.05 <= x <= .10) for x in net)
        phases.append({
            "cap": cap, "count": len(samples), "mean_net_pct": 100 * mean(net),
            "median_net_pct": 100 * median(net), "win_pct": 100 * mean(int(x > 0) for x in net),
            "mean_days": mean(held), "five_to_ten_count": hits, "five_to_ten_pct": 100 * hits / len(net),
        })
    windows, ranked_windows = [], []
    all_sessions = sorted(session_dates)
    for year, cohorts in sorted(periods.items()):
        entries = cohorts[40]
        start = min(trade.entry_date for trade in entries)
        end = max(trade.entry_date for trade in entries)
        last_exit = max(trade.exit_date for trades in cohorts.values() for trade in trades)
        sessions = [date for date in all_sessions if start <= date <= last_exit]
        for cap, trades in cohorts.items():
            window = {"start": start, "end": end, "cap": cap}
            windows.append({**window, **portfolio(trades, sessions)})
            ranked_windows.append({**window, **portfolio(trades, sessions, quality_key)})
    holdout = fresh_holdout(nifty, min(dates))
    report = {"start": min(dates), "end": max(dates), "symbols": len(symbols),
              "scope": "all-vcp", "cost_pct": swing.COST * 100, "results": phases, "windows": windows,
              "ranked_windows": ranked_windows, "holdout": holdout,
              "sizing_confirmation": sizing_confirmation(nifty, holdout),
              "portfolio": {"starting_capital": STARTING_CAPITAL, "position_budget": POSITION_BUDGET}}
    temp = SWING_EXIT_REPORT.with_suffix(".tmp")
    temp.write_text(json.dumps(report, indent=2, allow_nan=False))
    temp.replace(SWING_EXIT_REPORT)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    run()
