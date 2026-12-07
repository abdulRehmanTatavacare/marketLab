"""Test volatility-scaled calibration of the pre-open NIFTY closing interval."""
from datetime import date
import json
from math import ceil

import numpy as np
import pandas as pd

from sx import market
from . import breadth_holdout as replay, gap_backtest as gap
from .volatility_holdout import wilson

START = date(2025, 3, 17)
CALIBRATION = date(2025, 6, 2)
HOLDOUT = date(2025, 7, 15)
END = date(2025, 8, 29)
OUTPUT = market.DATA / "nifty_range_calibration_holdout.json"
COVERAGE = .8
INPUTS = ["gift", "regional", "trend"]


def cutoff(scores):
    """Finite-sample split-calibration rank, with no holdout outcomes used."""
    rank = ceil((len(scores) + 1) * COVERAGE)
    return float(np.sort(scores)[rank - 1])


def run(*, holdout=HOLDOUT, end=END, output=OUTPUT, width_multiplier=1.0):
    cash = replay.daily("NIFTY")
    rows, dates = replay.replay_rows(cash, START, end)
    prior = cash.close.shift()
    true_range = pd.concat([cash.high - cash.low, (cash.high - prior).abs(),
                            (cash.low - prior).abs()], axis=1).max(axis=1)
    volatility = (100 * true_range / prior).rolling(10).mean()
    for row in rows:
        row["scale"] = float(volatility.loc[date.fromisoformat(row["prior"])])
    data = pd.DataFrame(rows).dropna()
    data = data[data.scale > 0]
    fit = data[data.date < CALIBRATION]
    calibration = data[(data.date >= CALIBRATION) & (data.date < HOLDOUT)]
    test = data[data.date >= holdout]
    if min(map(len, (fit, calibration, test))) < 15:
        raise RuntimeError(f"Insufficient matched sessions: {[len(part) for part in (fit, calibration, test)]}")
    center, low, high = replay.fit_forecast(fit, calibration, test, INPUTS, "close_move")
    calibration_center, _, _ = replay.fit_forecast(fit, calibration, calibration, INPUTS, "close_move")
    errors = abs(calibration.close_move.to_numpy() - calibration_center)
    constant = cutoff(errors)
    scaled = width_multiplier * cutoff(errors / calibration.scale.to_numpy()) * test.scale.to_numpy()
    intervals = {"previous_method": (low, high),
                 "fixed_calibration": (center - constant, center + constant),
                 "volatility_scaled": (center - scaled, center + scaled)}
    reference = test.prior_close.to_numpy()
    actual = test.close_move.to_numpy()
    details = [{"date": str(d), "actual_close": round(r * (1 + a / 100), 2), "volatility_pct": float(v)}
               for d, r, a, v in zip(test.date, reference, actual, test.scale)]
    results = {}
    for name, (low, high) in intervals.items():
        hit = (actual >= low) & (actual <= high)
        hits = int(hit.sum())
        width = high - low
        score = width + 10 * (np.maximum(low - actual, 0) + np.maximum(actual - high, 0))
        results[name] = {"covered": hits, "coverage": hits / len(test),
                         "coverage_95_wilson": wilson(hits, len(test)),
                         "mean_width_points": float(np.mean(width * reference / 100)),
                         "interval_score_points": float(np.mean(score * reference / 100))}
        for i, row in enumerate(details):
            row[name] = {"low": round(reference[i] * (1 + low[i] / 100), 2),
                         "high": round(reference[i] * (1 + high[i] / 100), 2), "covered": bool(hit[i])}
    # Retrospective sensitivity only. This multiplier uses the holdout outcomes.
    sensitivity = {}
    for name, radius in (("fixed_calibration", np.full(len(test), constant)), ("volatility_scaled", scaled)):
        realized_scale = np.sort(abs(actual - center) / radius)[ceil(COVERAGE * len(test)) - 1]
        sensitivity[name] = {"multiplier": float(realized_scale),
                             "mean_width_points": float(np.mean(2 * radius * realized_scale * reference / 100))}
    report = {"holdout_start": str(holdout), "holdout_end": str(end),
              "fit_start": str(START), "calibration_start": str(CALIBRATION), "fit": len(fit), "calibration": len(calibration), "matched": len(test),
              "scheduled": sum(day >= holdout for day in dates), "decision_ist": "09:14",
              "target": "80% interval for the NIFTY closing level",
              "scale": "10 completed sessions of mean true range divided by prior close",
              "comparison": "Same fitted center for all intervals. Earlier archive unused in the prior closing-range holdouts.",
              "width_multiplier": width_multiplier, "results": results, "retrospective_width_at_80pct": sensitivity, "rows": details}
    gap.save_report(report, output)
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, indent=2))


if __name__ == "__main__":
    run()
