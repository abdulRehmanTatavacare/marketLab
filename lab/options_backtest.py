"""Replay Market Lab signals on official daily NIFTY option contracts."""
import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from io import BytesIO
import json
import math
from pathlib import Path
import tempfile
import time
from urllib.request import urlopen
from zipfile import is_zipfile

import pandas as pd

from . import india_signals as signals
from .bars import M

REPORTS = M.DATA / "nse_bhavcopy"
OUTPUT = M.DATA / "nifty_options_backtest.json"
ARCHIVE = "https://archives.nseindia.com/content/fo"
FIRST_FEE_DATE = date(2024, 7, 8)
OCTOBER_2024_FEES = date(2024, 10, 1)
IPFT_CHANGE = date(2026, 3, 1)
STT_CHANGE = date(2026, 4, 1)
DEFAULT_EQUITY = 500_000
STRATEGIES = {
    "vix": "India VIX",
    "turtle": "Turtle breakout",
    "trin": "TRIN",
    "pcr": "Put/call ratio",
}
COLUMNS = [
    "TradDt", "TckrSymb", "FinInstrmTp", "FinInstrmId", "FinInstrmNm",
    "FininstrmActlXpryDt", "StrkPric", "OptnTp", "OpnPric", "ClsPric", "SttlmPric",
    "TtlTradgVol", "NewBrdLotQty",
]


def report_path(session):
    return REPORTS / f"{session:%Y%m%d}.zip"


def download_reports(sessions):
    REPORTS.mkdir(parents=True, exist_ok=True)
    for session in sessions:
        path = report_path(session)
        if path.is_file():
            continue
        filename = f"BhavCopy_NSE_FO_0_0_0_{session:%Y%m%d}_F_0000.csv.zip"
        with urlopen(f"{ARCHIVE}/{filename}", timeout=20) as response:
            content = response.read()
        if not is_zipfile(BytesIO(content)):
            raise ValueError(f"NSE did not return a report ZIP for {session}.")
        with tempfile.NamedTemporaryFile(dir=REPORTS, delete=False) as temp:
            temp.write(content)
        Path(temp.name).replace(path)
        print(f"Downloaded NSE F&O report for {session}", flush=True)
        time.sleep(0.35)


def read_chain(session):
    frame = pd.read_csv(report_path(session), usecols=COLUMNS)
    frame = frame.loc[frame["TckrSymb"].eq("NIFTY") & frame["FinInstrmTp"].eq("IDO")].copy()
    if frame.empty or not frame["TradDt"].eq(session.isoformat()).all():
        raise ValueError(f"NSE report has no matching NIFTY contracts for {session}.")
    frame["FininstrmActlXpryDt"] = pd.to_datetime(frame["FininstrmActlXpryDt"]).dt.date
    frame = frame.set_index("FinInstrmId")
    if not frame.index.is_unique:
        raise ValueError(f"Duplicate NIFTY contract IDs in the NSE report for {session}.")
    return frame


def choose_contract(chain, session, spot, side):
    candidates = chain.loc[
        chain["OptnTp"].eq(side)
        & chain["TtlTradgVol"].ge(100)
        & chain["FininstrmActlXpryDt"].gt(session)
        & chain["NewBrdLotQty"].gt(0)
    ].copy()
    candidates["distance"] = (candidates["StrkPric"] - spot).abs()
    return candidates.sort_values(
        ["FininstrmActlXpryDt", "distance", "TtlTradgVol", "StrkPric"],
        ascending=[True, True, False, True],
    ).head(1)


def opening_price(chain, contract_id):
    if contract_id in chain.index:
        price = chain.at[contract_id, "OpnPric"]
        if math.isfinite(price) and price > 0:
            return float(price)
    return None


def order_fees(premium, quantity, session, brokerage, side):
    turnover = premium * quantity
    if session < OCTOBER_2024_FEES:
        # Historical retail pass-through rate published by Upstox.
        exchange_rate, ipft_rate = 0.000495, 0.000005
    elif session < IPFT_CHANGE:
        exchange_rate, ipft_rate = 0.0003503, 0.000005
    else:
        exchange_rate, ipft_rate = 0.000355299, 0.000000001
    exchange = turnover * exchange_rate
    ipft = turnover * ipft_rate
    sebi = turnover * 0.000001
    stt_rate = 0.001
    if session < OCTOBER_2024_FEES:
        stt_rate = 0.000625
    elif session >= STT_CHANGE:
        stt_rate = 0.0015
    return {
        "brokerage": brokerage,
        "exchange": exchange,
        "ipft": ipft,
        "sebi": sebi,
        "gst": 0.18 * (brokerage + exchange + ipft + sebi),
        "stamp": turnover * 0.00003 if side == "buy" else 0,
        "stt": math.floor(turnover * stt_rate + 0.5) if side == "sell" else 0,
    }


@dataclass(frozen=True)
class RiskBudget:
    risk_pct: float
    cash_buffer_pct: float = 10
    max_position_pct: float = 25

    def __post_init__(self):
        for name, value in vars(self).items():
            minimum = 0 if name == "cash_buffer_pct" else 0.000001
            maximum = 99.999999 if name == "cash_buffer_pct" else 100
            if not math.isfinite(value) or not minimum <= value <= maximum:
                raise ValueError(f"Invalid {name.replace('_', ' ')}.")

    def size(self, equity, premium, lot_size, session, brokerage):
        """Maximum whole lots after entry costs, assuming the premium goes to zero."""
        risk_budget = equity * self.risk_pct / 100
        # Reserve flat sell-side fees in case a low-value contract is closed for a small credit.
        exit_reserve = sum(order_fees(0, 0, session, brokerage, "sell").values())
        limits = {
            "Risk per trade": risk_budget - exit_reserve,
            "Position cap": equity * self.max_position_pct / 100,
            "Cash buffer": equity * (1 - self.cash_buffer_pct / 100),
        }
        binding = min(limits, key=limits.get)
        ceiling = limits[binding]
        per_lot_premium = premium * lot_size
        zero_lot_audit = {"limit": binding}
        if ceiling < per_lot_premium:
            return 0, zero_lot_audit
        # Entry fees are linear in buy turnover, plus flat brokerage and its GST.
        one_lot = order_fees(premium, lot_size, session, brokerage, "buy")
        fixed_cost = brokerage * 1.18
        per_lot = per_lot_premium + sum(one_lot.values()) - fixed_cost
        lots = max(0, math.floor((ceiling - fixed_cost) / per_lot))
        if not lots:
            return 0, zero_lot_audit
        return lots, {
            "limit": binding,
            "risk_budget": round(risk_budget, 2),
            "premium_at_risk": round(lots * per_lot + fixed_cost + exit_reserve, 2),
            "entry_equity": round(equity, 2),
        }


@dataclass
class Position:
    contract_id: int
    name: str
    side: str
    expiry: date
    strike: float
    lot_size: int
    quantity: int
    entry: date
    market_open: float
    last_mark: float
    sizing: dict | None = None


def close_trade(position, session, exit_price, reason, brokerage, slippage):
    quantity = position.quantity
    buy = position.market_open + slippage
    sell = exit_price if reason == "Expiry settlement" else max(0.05, exit_price - slippage)
    entry_fees = order_fees(buy, quantity, position.entry, brokerage, "buy")
    if reason == "Expiry settlement":
        exercise_rate = 0.0015 if session >= STT_CHANGE else 0.00125
        exit_fees = {"stt": math.floor(sell * quantity * exercise_rate + 0.5)}
    else:
        exit_fees = order_fees(sell, quantity, session, brokerage, "sell")
    fees = {key: round(amount + exit_fees.get(key, 0), 2) for key, amount in entry_fees.items()}
    gross = round((exit_price - position.market_open) * quantity, 2)
    slippage_cost = round(((buy - position.market_open) + (exit_price - sell)) * quantity, 2)
    total_cost = round(sum(fees.values()) + slippage_cost, 2)
    return {
        "contract": position.name,
        "side": position.side,
        "strike": position.strike,
        "expiry": position.expiry.isoformat(),
        "lot_size": position.lot_size,
        "quantity": quantity,
        "lots": quantity // position.lot_size,
        **(position.sizing or {}),
        "entry": position.entry.isoformat(),
        "exit": session.isoformat(),
        "entry_premium": position.market_open,
        "exit_premium": exit_price,
        "entry_fill": round(buy, 2),
        "exit_fill": round(sell, 2),
        "reason": reason,
        "gross": gross,
        "cost": total_cost,
        "slippage": slippage_cost,
        "fees": fees,
        "net": round(gross - total_cost, 2),
    }


def expiry_value(position, chain):
    if position.contract_id not in chain.index:
        raise ValueError(f"No NSE expiry settlement record for {position.name}.")
    value = chain.at[position.contract_id, "SttlmPric"]
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"No valid NSE expiry settlement value for {position.name}.")
    difference = float(value) - position.strike
    return max(0.0, difference if position.side == "CE" else -difference)


def end_of_day_value(position, chain, brokerage, slippage):
    """Mark open premium to the last traded close and deduct the entry costs."""
    if position.contract_id in chain.index:
        row = chain.loc[position.contract_id]
        if row["TtlTradgVol"] > 0 and math.isfinite(row["ClsPric"]) and row["ClsPric"] > 0:
            position.last_mark = float(row["ClsPric"])
    entry_fill = position.market_open + slippage
    fees = order_fees(entry_fill, position.quantity, position.entry, brokerage, "buy")
    return (position.last_mark - entry_fill) * position.quantity - sum(fees.values())


def maximum_drawdown(equity):
    peak_date, peak = equity[0]
    result = {"percent": 0.0, "amount": 0.0, "peak": None, "trough": None}
    for session, value in equity[1:]:
        if value >= peak:
            peak_date, peak = session, value
            continue
        amount = peak - value
        percent = 100 * amount / peak
        if percent > result["percent"]:
            result = {"percent": percent, "amount": amount, "peak": peak_date, "trough": session}
    result["percent"] = round(result["percent"], 4)
    result["amount"] = round(result["amount"], 2)
    return result


def replay(sessions, chains, history, target, lots, brokerage, slippage, initial_equity=DEFAULT_EQUITY, budget=None):
    trades = []
    equity = [[sessions[0].date().isoformat(), initial_equity]]
    realized = 0.0
    position = None
    skipped_entries = 0
    delayed_exits = 0
    risk_blocks = Counter()
    for previous, timestamp in zip(sessions, sessions[1:]):
        session = timestamp.date()
        chain = chains[session]
        direction = int(target.get(timestamp, 0))
        side = {1: "CE", -1: "PE"}.get(direction)
        final = timestamp == sessions[-1]
        settled_at_close = False
        if position and session > position.expiry:
            raise ValueError(f"NSE expiry session {position.expiry} for {position.name} is missing.")
        if position and (final or side != position.side or session == position.expiry):
            reason = "End of test" if final else "Expiry roll" if session == position.expiry else "Signal"
            price = opening_price(chain, position.contract_id)
            if price is None and session == position.expiry:
                price = expiry_value(position, chain)
                reason = "Expiry settlement"
                settled_at_close = True
            if price is None:
                delayed_exits += 1
            else:
                trade = close_trade(position, session, price, reason, brokerage, slippage)
                trades.append(trade)
                realized += trade["net"]
                position = None
        if position is None and side and not final and not settled_at_close:
            selection = choose_contract(chains[previous.date()], session, history.at[previous, "close"], side)
            contract_id = None if selection.empty else selection.index[0]
            price = opening_price(chain, contract_id)
            if price is None:
                skipped_entries += 1
            else:
                contract = chain.loc[contract_id]
                lot_size = int(contract["NewBrdLotQty"])
                if lot_size <= 0:
                    raise ValueError(f"Invalid NSE lot size for {contract['FinInstrmNm']} on {session}.")
                sized_lots, audit = lots, None
                if budget:
                    # A trade can only open while flat, including after a same-open exit.
                    sized_lots, audit = budget.size(
                        initial_equity + realized, price + slippage, lot_size, session, brokerage
                    )
                if sized_lots:
                    position = Position(
                        int(contract_id), contract["FinInstrmNm"], side, contract["FininstrmActlXpryDt"],
                        float(contract["StrkPric"]), lot_size, lot_size * sized_lots, session, price, price, audit,
                    )
                else:
                    risk_blocks[audit["limit"]] += 1
        unrealized = end_of_day_value(position, chain, brokerage, slippage) if position else 0
        equity.append([session.isoformat(), round(initial_equity + realized + unrealized, 2)])
    if position is not None:
        raise ValueError(f"Missing final-session open for {position.name}. Choose another end date.")
    return {
        "trades": trades,
        "gross": round(sum(trade["gross"] for trade in trades), 2),
        "cost": round(sum(trade["cost"] for trade in trades), 2),
        "net": round(realized, 2),
        "equity": equity,
        "max_drawdown": maximum_drawdown(equity),
        "wins": sum(trade["net"] > 0 for trade in trades),
        "skipped_entries": skipped_entries,
        "risk_blocks": dict(risk_blocks),
        "delayed_exits": delayed_exits,
    }


def backtest(start, end, lots, brokerage, slippage, fetch, initial_equity=DEFAULT_EQUITY, budgets=(), strategies=STRATEGIES):
    history = signals.daily_history("NIFTY")
    trading = history.loc[start.isoformat():end.isoformat()].index
    warmup = history.loc[history.index.date < start].tail(24).index
    if len(trading) < 2 or len(warmup) != 24 or start < FIRST_FEE_DATE:
        raise ValueError("Use at least two cached sessions from 8 July 2024 onward, with 24 earlier sessions for PCR.")
    dates = warmup.append(trading)
    if dates[0].date() < FIRST_FEE_DATE:
        raise ValueError("The 24-session PCR warm-up must also have NSE UDiFF reports from 8 July 2024 onward.")
    if fetch:
        download_reports(dates.date)
    missing = [session for session in dates.date if not report_path(session).is_file()]
    if missing:
        raise ValueError(f"Missing {len(missing)} NSE reports, starting {missing[0]}. Run with --download.")
    paths = [report_path(session) for session in dates.date]
    sessions = warmup[-1:].append(trading)
    chains = {session: read_chain(session) for session in sessions.date}
    results = {}
    risk_cases = [{"budget": vars(budget), "strategies": {}} for budget in budgets]
    for strategy, label in strategies.items():
        target = signals.run(strategy, "NIFTY", paths, 22)["position_at_open"]
        results[strategy] = {
            "label": label,
            **replay(sessions, chains, history, target, lots, brokerage, slippage, initial_equity),
        }
        for budget, case in zip(budgets, risk_cases):
            case["strategies"][strategy] = {
                "label": label,
                **replay(sessions, chains, history, target, 1, brokerage, slippage, initial_equity, budget),
            }
    return {
        "start": trading[0].date().isoformat(),
        "end": trading[-1].date().isoformat(),
        "sessions": len(trading),
        "reports": len(paths),
        "initial_equity": initial_equity,
        "lots": lots,
        "brokerage": brokerage,
        "slippage": slippage,
        "strategies": results,
        "risk_cases": risk_cases,
    }


def pcr_window_dates(start, end):
    """Partition the inclusive date range at calendar half-year boundaries."""
    while start <= end:
        next_half = date(start.year, 7, 1) if start.month <= 6 else date(start.year + 1, 1, 1)
        stop = min(end, next_half - timedelta(days=1))
        yield start, stop
        start = next_half


def saved_pcr_budgets(report):
    budgets = {
        case["budget"]["risk_pct"]: RiskBudget(**case["budget"])
        for case in report.get("risk_cases", [])
        if case["budget"]["risk_pct"] in {2, 3}
    }
    if budgets.keys() != {2, 3}:
        raise ValueError("The main comparison must include both 2% and 3% risk.")
    return budgets[2], budgets[3]


def replay_pcr_window(start, end, report, fetch):
    return backtest(
        start, end, 1, report["brokerage"], report["slippage"], fetch,
        report["initial_equity"], saved_pcr_budgets(report), {"pcr": STRATEGIES["pcr"]},
    )


def print_results(result):
    for key, strategy in result["strategies"].items():
        print(
            f"{strategy['label']}: {len(strategy['trades'])} trades, net INR {strategy['net']:,.2f}, "
            f"max drawdown {strategy['max_drawdown']['percent']:.2f}%"
        )
        for case in result["risk_cases"]:
            sized = case["strategies"][key]
            print(
                f"  {case['budget']['risk_pct']:g}% risk: {len(sized['trades'])} trades, net INR {sized['net']:,.2f}, "
                f"max drawdown {sized['max_drawdown']['percent']:.2f}%, "
                f"{sum(sized['risk_blocks'].values())} blocked entry attempts"
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--lots", type=int, default=1)
    parser.add_argument("--brokerage", type=float, default=20, help="rupees per executed order")
    parser.add_argument("--slippage", type=float, default=0.5, help="premium points per order")
    parser.add_argument("--initial-equity", type=float, default=DEFAULT_EQUITY, help="reference account balance in rupees")
    parser.add_argument(
        "--risk-pct", type=float, nargs="+",
        help="one or more maximum loss percentages of equity, including the fee reserve",
    )
    parser.add_argument("--cash-buffer-pct", type=float, default=10, help="cash to retain as a percentage of equity")
    parser.add_argument("--max-position-pct", type=float, default=25, help="max premium and entry fees as a percentage of equity")
    parser.add_argument("--download", action="store_true", help="fetch missing NSE archive reports")
    pcr_mode = parser.add_mutually_exclusive_group()
    pcr_mode.add_argument("--pcr-holdout", action="store_true",
                          help="append an earlier PCR-only test to the saved comparison")
    pcr_mode.add_argument("--pcr-windows", action="store_true",
                          help="add independent PCR comparisons split at calendar half-years")
    args = parser.parse_args()
    if args.lots < 1 or any(not math.isfinite(x) or x < 0 for x in (args.brokerage, args.slippage)):
        parser.error("lots must be positive and brokerage and slippage must be finite and nonnegative")
    if not math.isfinite(args.initial_equity) or args.initial_equity <= 0:
        parser.error("initial equity must be finite and positive")
    try:
        if args.risk_pct is not None and args.lots != 1:
            parser.error("--risk-pct compares against a fixed one-lot baseline")
        budgets = tuple(
            RiskBudget(percent, args.cash_buffer_pct, args.max_position_pct)
            for percent in dict.fromkeys(args.risk_pct or [])
        )
        if args.pcr_holdout or args.pcr_windows:
            if not OUTPUT.is_file():
                parser.error("Generate the main comparison before adding PCR windows.")
            report = json.loads(OUTPUT.read_text())
            main_start = date.fromisoformat(report["start"])
            main_end = date.fromisoformat(report["end"])
            if args.pcr_holdout:
                if args.end >= main_start:
                    parser.error("The holdout must end before the main comparison starts.")
                result = replay_pcr_window(args.start, args.end, report, args.download)
                report["pcr_holdout"] = result
                results = [result]
            else:
                if not main_start <= args.start <= args.end <= main_end:
                    parser.error("PCR comparison windows must fall within the saved main period.")
                ranges = pcr_window_dates(args.start, args.end)
                results = [replay_pcr_window(start, end, report, args.download) for start, end in ranges]
                report["pcr_windows"] = results
        else:
            result = backtest(
                args.start, args.end, args.lots, args.brokerage, args.slippage, args.download,
                args.initial_equity, budgets,
            )
            report = result
            results = [result]
        with tempfile.NamedTemporaryFile(mode="w", dir=OUTPUT.parent, delete=False) as temp:
            json.dump(report, temp, allow_nan=False)
        Path(temp.name).replace(OUTPUT)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    for result in results:
        print(f"{result['start']} to {result['end']} · {result['sessions']} sessions")
        print_results(result)


if __name__ == "__main__":
    main()
