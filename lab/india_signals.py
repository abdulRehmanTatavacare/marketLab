"""End-of-day Indian market research signals using the Market Lab cache."""
import argparse
import math
from pathlib import Path

import numpy as np
import pandas as pd

from . import bars


def daily_history(symbol):
    frame = bars.load(symbol, "1d")
    if frame is None or frame.empty:
        raise ValueError(f"No daily history for {symbol}. Run bash install.sh first.")
    frame = frame.sort_index().copy()
    frame.index = frame.index.normalize()
    return frame


def put_call_ratio(files, symbol):
    """Aggregate all expiries and strikes by session using NSE UDiFF open interest."""
    reports = []
    seen_dates = set()
    for file in files:
        report = pd.read_csv(file, usecols=["TradDt", "TckrSymb", "OptnTp", "OpnIntrst"])
        dates = set(report["TradDt"].dropna())
        if dates & seen_dates:
            raise ValueError(f"Duplicate NSE report date in {file}.")
        seen_dates.update(dates)
        reports.append(report.loc[
            report["TckrSymb"].eq(symbol) & report["OptnTp"].isin(["CE", "PE"])
        ])
    options = pd.concat(reports, ignore_index=True)
    options["date"] = pd.to_datetime(options["TradDt"], format="%Y-%m-%d")
    options["OpnIntrst"] = pd.to_numeric(options["OpnIntrst"], errors="raise")
    if options.empty:
        raise ValueError(f"No {symbol} options found in these NSE reports.")
    totals = options.groupby(["date", "OptnTp"])["OpnIntrst"].sum(min_count=1).unstack()
    totals = totals.reindex(columns=["CE", "PE"])
    ratio = totals["PE"].div(totals["CE"].where(totals["CE"] > 0)).dropna()
    return ratio.tz_localize(bars.M.IST)


def trading_index(close):
    """Calculate TRIN from available NSE equity bars in the local cache."""
    names = sorted(path.stem for path in (bars.ROOT / "1d").glob("*.pkl")
                   if path.stem not in bars.INDICES)
    if not names:
        raise ValueError("TRIN needs cached daily NSE stock history.")
    breadth = []
    for symbol in names:
        stock = daily_history(symbol).reindex(close.index)
        change = stock["close"].diff()
        volume = stock["volume"]
        advances = change.gt(0) & volume.gt(0)
        declines = change.lt(0) & volume.gt(0)
        breadth.append(pd.DataFrame({
            "advances": advances.astype(int),
            "declines": declines.astype(int),
            "up_volume": volume.where(advances, 0),
            "down_volume": volume.where(declines, 0),
        }))
    totals = pd.concat(breadth).groupby(level=0).sum()
    counts = totals["advances"].div(totals["declines"].replace(0, np.nan))
    volume = totals["up_volume"].div(totals["down_volume"].replace(0, np.nan))
    return counts.div(volume).replace([np.inf, -np.inf], np.nan)


def turtle(close):
    prior = close.shift().rolling(55)
    position = 0
    positions = []
    for price, high, low, mean in zip(close, prior.max(), prior.min(), prior.mean()):
        if price > high:
            position = 1
        elif price < low:
            position = -1
        elif position * (price - mean) < 0:
            position = 0
        positions.append(position)
    return positions


def vix_threshold(close, vix, threshold):
    entry = None
    positions = []
    for price, reading in zip(close, vix):
        if entry is None:
            if reading >= threshold:
                entry = price
        elif price >= entry * 1.05 or price <= entry * 0.95:
            entry = None
        positions.append(int(entry is not None))
    return positions


def band_signal(indicator, window):
    history = indicator.shift().rolling(window)
    center = history.mean()
    spread = history.std()
    z = indicator.sub(center).div(spread.where(spread > 0))
    position = 0
    positions = []
    for previous, current in zip(z.shift(), z):
        if position and (current * position <= 0 or current * position >= 3.5):
            position = 0
        elif not position:
            if previous <= 1.5 < current < 3.5:
                position = 1
            elif previous >= -1.5 > current > -3.5:
                position = -1
        positions.append(position)
    return positions


def run(strategy, symbol, reports, threshold):
    history = daily_history(symbol)
    result = history[["open", "close"]].copy()
    if strategy == "turtle":
        result["signal_at_close"] = turtle(result["close"])
    elif strategy == "vix":
        result["india_vix"] = daily_history("INDIAVIX")["close"]
        if not result["india_vix"].notna().any():
            raise ValueError("The symbol and India VIX histories have no overlapping dates.")
        result["signal_at_close"] = vix_threshold(
            result["close"], result["india_vix"], threshold
        )
    else:
        if strategy == "trin":
            result["trin"] = trading_index(result["close"])
            indicator = np.log(result["trin"].where(result["trin"] > 0))
            window = 22
        else:
            result["pcr_oi"] = put_call_ratio(reports, symbol)
            indicator = result["pcr_oi"]
            window = 20
        available = indicator.dropna()
        if len(available) < window + 2:
            raise ValueError(f"{strategy.upper()} needs at least {window + 2} overlapping daily readings.")
        result = result.loc[available.index.min():available.index.max()].copy()
        result["signal_at_close"] = band_signal(indicator.reindex(result.index), window)
    # A close signal becomes executable at the next session's open.
    result["position_at_open"] = result["signal_at_close"].shift(fill_value=0)
    result["gross_underlying_return"] = result["position_at_open"] * (
        result["open"].shift(-1).div(result["open"]) - 1
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("strategy", choices=["vix", "turtle", "trin", "pcr"])
    parser.add_argument("--symbol", default="NIFTY", help="Market Lab symbol, e.g. NIFTY or RELIANCE")
    parser.add_argument("--bhavcopy", type=Path, nargs="+", default=[],
                        help="NSE UDiFF F&O daily CSVs or single-CSV ZIPs for PCR")
    parser.add_argument("--vix-threshold", type=float, default=22)
    parser.add_argument("--output", type=Path, help="Write the full signal history to CSV")
    args = parser.parse_args()
    if args.strategy == "pcr" and not args.bhavcopy:
        parser.error("pcr requires --bhavcopy")
    if not math.isfinite(args.vix_threshold) or args.vix_threshold <= 0:
        parser.error("--vix-threshold must be finite and positive")
    symbol = args.symbol.strip().upper()
    if not symbol or not all(c.isalnum() or c in "-&_" for c in symbol):
        parser.error("invalid Market Lab symbol")
    try:
        result = run(args.strategy, symbol, args.bhavcopy, args.vix_threshold)
        if args.output:
            result.to_csv(args.output, index_label="session_ist")
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(result.tail(5).to_string())
    print("Gross underlying open-to-open returns before costs. Signals: -1 short, 0 flat, 1 long.")


if __name__ == "__main__":
    main()
