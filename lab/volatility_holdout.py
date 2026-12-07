"""Compare pre-open NIFTY signals on a later chronological holdout."""
from datetime import date
import json
from math import sqrt

import numpy as np
import pandas as pd

from sx import market
from . import breadth_holdout as replay, gap_backtest as gap

START = date(2026, 3, 16)
CALIBRATION = date(2026, 9, 1)
HOLDOUT = date(2026, 10, 23)
END = date(2026, 12, 7)
OUTPUT = market.DATA / "nifty_volatility_gap_holdout.json"


def wilson(hits, count):
    p = hits / count
    z = 1.96
    center = p + z * z / (2 * count)
    margin = z * sqrt(p * (1 - p) / count + z * z / (4 * count**2))
    denominator = 1 + z * z / count
    return [(center - margin) / denominator, (center + margin) / denominator]


def run():
    cash = replay.daily("NIFTY")
    rows, dates = replay.replay_rows(cash, START, END)
    prior_close = cash.close.shift()
    true_range = pd.concat([cash.high - cash.low, (cash.high - prior_close).abs(),
                            (cash.low - prior_close).abs()], axis=1).max(axis=1)
    atr = 100 * (true_range / prior_close).rolling(10).mean()
    for row in rows:
        row["volatility"] = float(atr.loc[date.fromisoformat(row["prior"])])
        row["gap_size"] = abs(row["gift"])
    data = pd.DataFrame(rows).dropna()
    train = data.loc[data.date < CALIBRATION].copy()
    calibration = data.loc[(data.date >= CALIBRATION) & (data.date < HOLDOUT)].copy()
    test = data.loc[data.date >= HOLDOUT].copy()
    if min(map(len, (train, calibration, test))) < 15:
        raise RuntimeError("Fewer than 15 matched sessions in one chronological split")
    baseline = ["gift", "regional", "trend"]
    models = {"baseline": baseline, "volatility": baseline + ["volatility"],
              "gap_size": baseline + ["gap_size"], "both": baseline + ["volatility", "gap_size"]}
    reference = test.prior_close.to_numpy()
    close_move = test.close_move.to_numpy()
    actual = test.direction_move.map(replay.direction).to_numpy()
    raw_direction = test.current_score.to_numpy()
    base_direction = replay.fit_forecast(train, calibration, test, baseline, "direction_move")
    outcomes, detail = {}, {}
    for name, columns in models.items():
        direction = replay.fit_forecast(train, calibration, test, columns, "direction_move")
        predicted = [replay.direction(score) for score in raw_direction + (direction - base_direction)]
        point, low, high = replay.fit_forecast(train, calibration, test, columns, "close_move")
        covered = (close_move >= low) & (close_move <= high)
        width = high - low
        interval_score = width + 10 * (np.maximum(low - close_move, 0) + np.maximum(close_move - high, 0))
        hits = int(covered.sum())
        outcomes[name] = {"direction_correct": int(np.sum(predicted == actual)), "closes_covered": hits,
                          "coverage": hits / len(test), "coverage_95_wilson": wilson(hits, len(test)),
                          "mean_width_points": float(np.mean(width * reference / 100)),
                          "interval_score_points": float(np.mean(interval_score * reference / 100)),
                          "close_mae_points": float(np.mean(abs(point - close_move) * reference / 100))}
        detail[name] = [{"direction": d, "low": round(ref * (1 + lo / 100), 2),
                         "high": round(ref * (1 + hi / 100), 2), "covered": bool(hit)}
                        for d, ref, lo, hi, hit in zip(predicted, reference, low, high, covered)]
    report = {"holdout_start": str(HOLDOUT), "holdout_end": str(END),
              "scheduled_holdout": sum(d >= HOLDOUT for d in dates),
              "train": len(train), "calibration": len(calibration), "holdout": len(test),
              "decision_ist": "09:14", "direction_target": "Close vs open with ±0.25% neutral band",
              "range_target": "80% closing-price interval anchored to prior close",
              "volatility": "Mean true range as percent of prior close across 10 completed sessions",
              "gap_size": "Absolute estimated pre-open GIFT gap. Signed GIFT gap is already a baseline input.",
              "neutral_correct": int(np.sum(actual == "Neutral")),
              "models": outcomes,
              "rows": [{"date": str(row.date), "actual_direction": actual[i],
                        "actual_close": round(reference[i] * (1 + close_move[i] / 100), 2),
                        **{name: values[i] for name, values in detail.items()}}
                       for i, row in enumerate(test.itertuples(index=False))]}
    gap.save_report(report, OUTPUT)
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, indent=2))


if __name__ == "__main__":
    run()
