"""Point-in-time breadth replay against the current pre-open NIFTY sentiment."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
import json
from unittest.mock import patch

import numpy as np
import pandas as pd

from sx import market, universe
from . import bars, gap_backtest as gap, gap_inputs_backtest as inputs, market_overview as overview

START = date(2026, 3, 16)
CALIBRATION = date(2026, 7, 1)
HOLDOUT = date(2026, 9, 1)
END = date(2026, 10, 22)
OUTPUT = market.DATA / "breadth_sector_holdout.json"
SECTORS = ("BANKNIFTY", "NIFTYIT", "NIFTYAUTO", "NIFTYPHARMA", "NIFTYFMCG",
           "NIFTYMETAL", "NIFTYREALTY", "NIFTYENERGY", "NIFTYINFRA", "NIFTYPSUBANK")
LABELS = {"Gap up": "Bullish", "Gap down": "Bearish", "Flat": "Neutral"}


def daily(symbol):
    frame = bars.load(symbol, "1d").copy()
    frame.index = frame.index.date
    return frame


def features(cash):
    members = universe.nifty500()
    stock = {}
    for symbol in members:
        frame = bars.load(symbol, "1d")
        if frame is None or len(frame) < 60 or frame["volume"].fillna(0).max() <= 0:
            continue
        series = frame["close"].copy()
        series.index = series.index.date
        stock[symbol] = series
    prices = pd.DataFrame(stock).reindex(cash.index)
    moves = prices.pct_change(fill_method=None)
    participation = np.sign(moves).mean(axis=1).where(moves.count(axis=1) >= .8 * len(stock))
    above50 = prices.gt(prices.rolling(50).mean()).sum(axis=1) / prices.rolling(50).count().eq(50).sum(axis=1)
    peers = pd.DataFrame({symbol: daily(symbol)["close"] for symbol in SECTORS}).reindex(cash.index)
    peer_returns = peers.pct_change(5, fill_method=None)
    relative = peer_returns.sub(cash["close"].pct_change(5), axis=0)
    sector = relative.gt(0).sum(axis=1) / relative.count(axis=1)
    result = pd.DataFrame({"breadth_5": participation.rolling(5).mean(),
                           "breadth_trend": above50.diff(5),
                           "sector_confirmation": sector.where(relative.count(axis=1) >= 8) - .5})
    return result, len(stock)


def direction(value):
    return LABELS[overview.gap_label(value)]


def fit_forecast(train, calibration, test, columns, target):
    x, y = train[columns].to_numpy(), train[target].to_numpy()
    center, spread = x.mean(axis=0), x.std(axis=0)
    spread[spread == 0] = 1
    def design(frame):
        return np.column_stack([np.ones(len(frame)), (frame[columns].to_numpy() - center) / spread])
    matrix = design(train)
    penalty = np.diag([0, *([5] * len(columns))])
    weights = np.linalg.solve(matrix.T @ matrix + penalty, matrix.T @ y)
    point = design(test) @ weights
    if target == "direction_move":
        return point
    residuals = calibration[target].to_numpy() - design(calibration) @ weights
    low, high = np.quantile(residuals, [.1, .9])
    return point, point + low, point + high


def replay_rows(cash, start, end):
    earlier = cash.index[cash.index < start][-1]
    dates = list(cash.loc[start:end].index)
    cash_rows = {d: [None, r.open, r.high, r.low, r.close] for d, r in cash.iterrows()}
    availability = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = {
            "gift": pool.submit(gap.candles, overview.GIFT, "minutes/5", earlier, end),
            "global": pool.submit(inputs.load_global, earlier - timedelta(days=5), end)}
        for key, request in requests.items():
            try:
                availability[key] = request.result()
            except (OSError, ValueError, KeyError) as error:
                raise RuntimeError(f"Historical {key} feed could not be replayed: {error}") from error
    rows = []
    for cue in gap.evaluate(cash_rows, availability["gift"], dates, earlier)["rows"]:
        day = date.fromisoformat(cue["date"])
        prior = date.fromisoformat(cue["previous_session"])
        decision = datetime.combine(day, gap.DECISION, market.IST)
        anchor = datetime.combine(prior, time(15, 30), market.IST)
        region, details = inputs.global_cue(availability["global"], anchor, decision)
        quotes = {name: {"change_pct": info["pct"], "time": info["bar_end"]} for name, info in details.items()}
        gift = cue["predicted_pct"]
        with patch.object(overview, "completed_cash_session", return_value=prior), patch.object(
                overview, "nifty_history", return_value=cash[["open", "close"]]):
            structure = overview.nifty_structure(decision, {}, 0)
            sentiment = overview.sentiment(decision, quotes, {}, "pre-open", {"pct": gift}, structure)
        if gift is None or region is None or structure is None:
            continue
        score = (gift + 2 * overview.regional_move(decision, quotes)
                 + structure["direction"] * overview.THRESHOLD * 2) / 4
        if direction(score) != sentiment["label"]:
            raise RuntimeError("Reconstructed score differs from the current sentiment rule")
        actual = cash.loc[day]
        rows.append({"date": day, "prior": prior.isoformat(), "current": sentiment["label"], "current_score": score,
                     "gift": gift, "regional": region, "trend": structure["direction"],
                     "direction_move": 100 * (actual.close / actual.open - 1),
                     "close_move": 100 * (actual.close / cash.loc[prior, "close"] - 1),
                     "prior_close": float(cash.loc[prior, "close"])})
    return rows, dates


def run():
    cash = daily("NIFTY")
    rows, dates = replay_rows(cash, START, END)
    feature_rows, universe = features(cash)
    for row in rows:
        row.update(feature_rows.loc[date.fromisoformat(row["prior"])].to_dict())
    data = pd.DataFrame(rows).dropna()
    train = data[data.date < CALIBRATION]
    calibration = data[(data.date >= CALIBRATION) & (data.date < HOLDOUT)]
    test = data[data.date >= HOLDOUT].copy()
    if min(len(train), len(calibration), len(test)) < 15:
        raise RuntimeError(f"Insufficient matched data: {[len(part) for part in (train, calibration, test)]}")
    actual = test.direction_move.map(direction).to_numpy()
    reference = test.prior_close.to_numpy()
    moves = test.close_move.to_numpy()
    baseline = ["gift", "regional", "trend"]
    specs = {"baseline": baseline, "breadth": baseline + ["breadth_5", "breadth_trend"],
             "sector": baseline + ["sector_confirmation"],
             "combined": baseline + ["breadth_5", "breadth_trend", "sector_confirmation"]}
    outcomes = {"current_rule": {"direction_accuracy": float(np.mean(test.current == actual))},
                "always_neutral": {"direction_accuracy": float(np.mean(actual == "Neutral"))}}
    predictions = {}
    base_direction = fit_forecast(train, calibration, test, baseline, "direction_move")
    for name, columns in specs.items():
        forecast = fit_forecast(train, calibration, test, columns, "direction_move")
        predicted = np.array([direction(v) for v in forecast])
        anchored = np.array([direction(v) for v in test.current_score.to_numpy() + forecast - base_direction])
        point, low, high = fit_forecast(train, calibration, test, columns, "close_move")
        covered = (moves >= low) & (moves <= high)
        interval = high - low + 10 * (np.maximum(low - moves, 0) + np.maximum(moves - high, 0))
        outcomes[name] = {
            "direction_accuracy": float(np.mean(predicted == actual)),
            "anchored_direction_accuracy": float(np.mean(anchored == actual)),
            "anchored_direction_correct": int(np.sum(anchored == actual)),
            "direction_correct": int(np.sum(predicted == actual)),
            "forecast_classes": dict(Counter(predicted.tolist())),
            "range_coverage": float(np.mean(covered)),
            "mean_width_points": float(np.mean((high - low) * reference / 100)),
            "interval_score_points": float(np.mean(interval * reference / 100)),
            "close_mae_points": float(np.mean(abs(point - moves) * reference / 100))}
        predictions[name] = [{"direction": d, "range_low": round(p * (1 + lo / 100), 2),
                              "range_high": round(p * (1 + hi / 100), 2), "anchored_direction": a}
                             for d, p, lo, hi, a in zip(predicted, reference, low, high, anchored)]
    report = {"holdout_start": str(HOLDOUT), "holdout_end": str(END),
              "scheduled_holdout": sum(d >= HOLDOUT for d in dates),
              "train": len(train), "calibration": len(calibration), "holdout": len(test),
              "stock_universe": universe, "sector_indices": SECTORS,
              "direction": "09:14 forecast of NIFTY close vs open, ±0.25% neutral",
              "range": "80% interval for NIFTY closing price using the previous close as reference",
              "actual_classes": dict(Counter(actual.tolist())), "models": outcomes,
              "limitations": ["Current NIFTY 500 membership reconstructed historically, without point-in-time membership.",
                              "Previous close and daily stock data only for breadth and sector inputs.",
                              "The anchored directional comparison was added after inspecting the first fit and is exploratory.",
                              "Regional historical candles approximate live quote changes. FII/DII is context only."],
              "rows": [{"date": str(row.date), "actual_direction": actual[i],
                        "actual_close": round(reference[i] * (1 + moves[i] / 100), 2),
                        **{name: value[i] for name, value in predictions.items()}}
                       for i, row in enumerate(test.itertuples(index=False))]}
    gap.save_report(report, OUTPUT)
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, indent=2))


if __name__ == "__main__":
    run()
