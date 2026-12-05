"""Replay intraday PCR from archived NSE snapshots, independently of daily signals."""
import argparse
import json
import tempfile
from collections import Counter
from datetime import date, datetime, time, timedelta
from itertools import groupby
from pathlib import Path
from urllib.error import HTTPError

import pandas as pd

from . import chain_archive as archive
from . import options_backtest as options
from .india_signals import band_signal
from sx import market

OUTPUT = market.DATA / "intraday_pcr_backtest.json"
START = time(9, 20)
END = time(15, 25)
POLICIES = {"One lot": None, "2% risk": options.RiskBudget(2), "3% risk": options.RiskBudget(3)}
BROKERAGE = 20
SLIPPAGE = 0.5


def bar_grid(session, snapshots):
    """Use only snapshots received by each completed five-minute boundary."""
    points = iter(snapshots)
    pending = next(points, None)
    latest = None
    bars = []
    boundary = datetime.combine(session, START, market.IST)
    while boundary.time() <= END:
        while pending and datetime.fromisoformat(pending["received"]) <= boundary:
            latest, pending = pending, next(points, None)
        if (latest is None or latest["pcr"] is None
                or (boundary - datetime.fromisoformat(latest["as_of"])).total_seconds() > 90):
            return None
        bars.append((boundary, latest))
        boundary += timedelta(minutes=5)
    if len({snapshot["expiry"] for _, snapshot in bars}) != 1:
        return None
    return bars


def _contracts(session, expiry):
    chain = options.read_chain(session)
    mask = chain["FininstrmActlXpryDt"].eq(date.fromisoformat(expiry))
    return {(row["StrkPric"], row["OptnTp"]): row for row in chain.loc[mask].to_dict("records")}


def _quote(snapshot, strike, side, field):
    leg_key = "call" if side == "CE" else "put"
    leg = next((row[leg_key] for row in snapshot["rows"] if row["strike"] == strike), None)
    value = leg.get(field) if leg else None
    return value if value is not None and value > 0 else None


def replay_day(session, bars, contracts, starting_equity, budget):
    targets = band_signal(pd.Series([snapshot["pcr"] for _, snapshot in bars]), 20)
    realized = 0.0
    marks = []
    trades = []
    blocks = Counter()
    missed = 0
    position = None
    entry_time = None
    for i in range(1, len(bars)):
        timestamp, snapshot = bars[i]
        previous = bars[i - 1][1]
        side = {1: "CE", -1: "PE"}.get(targets[i - 1])
        final = i == len(bars) - 1
        bid = _quote(snapshot, position.strike, position.side, "bid") if position else None
        if position and (final or position.side != side) and bid is not None:
            trade = options.close_trade(position, session, bid, "Session close" if final else "Signal",
                                        BROKERAGE, SLIPPAGE)
            trades.append({**trade, "entry_time": entry_time, "exit_time": timestamp.isoformat()})
            realized += trade["net"]
            position = None
        if final and position:
            return None
        if not position and side and not final:
            spot = previous["spot"]
            leg = "call" if side == "CE" else "put"
            strikes = [row["strike"] for row in previous["rows"]
                       if row[leg] and (row["strike"], side) in contracts]
            strike = min(strikes, key=lambda value: (abs(value - spot), value)) if strikes and spot is not None else None
            ask = _quote(snapshot, strike, side, "ask") if strike is not None else None
            if ask is None:
                missed += 1
            else:
                contract = contracts[strike, side]
                lot_size = int(contract["NewBrdLotQty"])
                if lot_size <= 0:
                    raise ValueError("Invalid NSE lot size in derivatives report.")
                lots, audit = budget.size(starting_equity + realized, ask + SLIPPAGE, lot_size, session, BROKERAGE) if budget else (1, None)
                if lots:
                    quantity = lots * lot_size
                    position = options.Position(
                        0, contract["FinInstrmNm"], side, date.fromisoformat(snapshot["expiry"]),
                        strike, lot_size, quantity, session, ask,
                        _quote(snapshot, strike, side, "bid") or 0, audit,
                    )
                    entry_time = timestamp.isoformat()
                else:
                    blocks[audit["limit"]] += 1
        equity = starting_equity + realized
        if position:
            bid = _quote(snapshot, position.strike, position.side, "bid")
            if bid is not None:
                position.last_mark = bid
            buy = position.market_open + SLIPPAGE
            entry_fees = sum(options.order_fees(buy, position.quantity, session, BROKERAGE, "buy").values())
            equity += (position.last_mark - buy) * position.quantity - entry_fees
        marks.append([timestamp.isoformat(), round(equity, 2)])
    return {"equity": marks, "trades": trades, "blocked": sum(blocks.values()), "missed": missed, "net": realized}


def run(start=None, end=None, download_lots=False):
    begin = datetime.combine(start, time.min, market.IST) if start else None
    until = datetime.combine(end + timedelta(days=1), time.min, market.IST) if end else None
    counts = {"used_sessions": [], "skipped": {}}
    results = {name: {"trades": [], "equity": [], "net": 0.0, "blocked": 0, "missed": 0}
               for name in POLICIES}
    for day, entries in groupby(archive.iter_live(start=begin, end=until), key=lambda x: x["received"][:10]):
        session = date.fromisoformat(day)
        bars = bar_grid(session, entries)
        if bars is None:
            counts["skipped"][day] = "Incomplete five-minute snapshot coverage."
            continue
        if not options.report_path(session).is_file() and download_lots:
            try:
                options.download_reports([session])
            except HTTPError as error:
                if error.code != 404:
                    raise
        if not options.report_path(session).is_file():
            counts["skipped"][day] = "Awaiting the NSE derivatives report for historical lot sizes."
            continue
        expiry = bars[0][1]["expiry"]
        contracts = _contracts(session, expiry)
        if not contracts:
            counts["skipped"][day] = "Historical lot sizes unavailable for the recorded expiry."
            continue
        runs = {name: replay_day(session, bars, contracts, options.DEFAULT_EQUITY + results[name]["net"], budget)
                for name, budget in POLICIES.items()}
        if any(run is None for run in runs.values()):
            counts["skipped"][day] = "A position had no recorded bid at the required closing time."
            continue
        counts["used_sessions"].append(day)
        for name, result in results.items():
            run_result = runs[name]
            if not result["equity"]:
                result["equity"].append([datetime.combine(session, time(9, 15), market.IST).isoformat(),
                                         options.DEFAULT_EQUITY])
            result["equity"].extend(run_result["equity"])
            result["trades"].extend(run_result["trades"])
            for key in ("net", "blocked", "missed"):
                result[key] += run_result[key]
    for result in results.values():
        result["net"] = round(result["net"], 2)
        result["max_drawdown"] = options.maximum_drawdown(result["equity"]) if result["equity"] else None
    return {**counts, "results": results if counts["used_sessions"] else {},
            "built_at": market.now_ist().isoformat(timespec="seconds"), "initial_equity": options.DEFAULT_EQUITY}


def status():
    report = json.loads(OUTPUT.read_text()) if OUTPUT.is_file() else None
    if report:
        report["results"] = {
            name: {
                "net": row["net"], "max_drawdown": row["max_drawdown"], "blocked": row["blocked"],
                "missed": row["missed"], "closed_trades": len(row["trades"]),
            } for name, row in report["results"].items()
        }
    return {"archive": archive.coverage(), "replay": report}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--download-lots", action="store_true", help="fetch missing daily NSE lot-size reports")
    args = parser.parse_args()
    if args.start and args.end and args.start > args.end:
        parser.error("Start must be on or before end.")
    report = run(args.start, args.end, args.download_lots)
    with tempfile.NamedTemporaryFile(mode="w", dir=OUTPUT.parent, delete=False) as temp:
        json.dump(report, temp, allow_nan=False)
    Path(temp.name).replace(OUTPUT)
    print(f'{len(report["used_sessions"])} eligible sessions; {len(report["skipped"])} skipped.')
    if not report["results"]:
        print("No eligible intraday comparison yet.")
    for name, row in report["results"].items():
        print(f'{name}: net INR {row["net"]:,.2f}, max drawdown {row["max_drawdown"]["percent"]:.2f}%, '
              f'{row["blocked"]} blocked entries')


if __name__ == "__main__":
    main()
