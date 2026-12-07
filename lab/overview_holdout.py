"""Replay the Home outlook and sentiment before the cash open on untouched sessions."""
from collections import Counter
from datetime import date, datetime, time, timedelta
import json
from statistics import mean
from unittest.mock import patch

from sx import market
from . import gap_backtest as replay, market_overview as overview

OUTPUT = market.DATA / "overview_confidence_holdout.json"
HOLDOUT_END = date(2026, 3, 12)
SESSION_COUNT = 90


def accuracy_summary(rows, name):
    scored = [row for row in rows if name in row]
    hits = [row[name]["correct"] for row in scored]
    levels = {}
    for low, high in ((0, 39), (40, 59), (60, 79), (80, 100)):
        group = [row[name]["correct"] for row in scored if low <= row[name]["confidence"] <= high]
        if group:
            levels[f"{low}–{high}"] = {"sessions": len(group), "correct": sum(group), "accuracy": mean(group)}
    exact = {}
    for confidence in sorted({row[name]["confidence"] for row in scored}):
        group = [row[name]["correct"] for row in scored if row[name]["confidence"] == confidence]
        exact[confidence] = {"sessions": len(group), "correct": sum(group), "accuracy": mean(group)}

    # AUC measures whether confidence ranks correct calls above incorrect calls.
    positive = [row[name]["confidence"] for row in scored if row[name]["correct"]]
    negative = [row[name]["confidence"] for row in scored if not row[name]["correct"]]
    auc = mean((win > loss) + 0.5 * (win == loss) for win in positive for loss in negative) if positive and negative else None
    actual = Counter(row[name]["actual"] for row in scored)
    return {"sessions": len(scored), "correct": sum(hits), "accuracy": mean(hits) if hits else None,
            "rank_auc": auc, "actual_counts": dict(actual), "confidence_bands": levels, "confidence_levels": exact}


def evaluate_holdout(daily, sessions, previous, gifts, history, holidays):
    results = []
    baseline = replay.evaluate(daily, gifts, sessions, previous)
    with patch.object(market, "holidays", return_value=holidays), patch.object(overview, "nifty_history", return_value=history):
        for row in baseline["rows"]:
            day = date.fromisoformat(row["date"])
            decision = datetime.combine(day, replay.DECISION, market.IST)
            structure = overview.nifty_structure(decision, {}, 0)
            move = row["predicted_pct"]
            gift_gap = {"label": "Unavailable"}
            if move is not None:
                gift_gap = {"label": overview.gap_label(move, overview.LIVE_GAP_THRESHOLD),
                            "pct": move, "note": "Pre-open GIFT NIFTY move"}
            result = {"date": row["date"], "gift_available": move is not None}
            outlook = overview.opening_hypothesis(gift_gap, structure, {}, decision, "pre-open")
            if row["actual"] is not None and "confidence" in outlook:
                result["outlook"] = {**outlook, "actual": row["actual"],
                                     "correct": outlook["label"] == row["actual"]}
            sentiment = overview.sentiment(decision, {}, {}, "pre-open", gift_gap, structure)
            if day in daily and "confidence" in sentiment:
                open_price, close_price = daily[day][1], daily[day][4]
                if overview.valid_price(open_price) and overview.valid_price(close_price):
                    direction = overview.gap_label(100 * (close_price / open_price - 1))
                    actual = {"Gap up": "Bullish", "Gap down": "Bearish", "Flat": "Neutral"}[direction]
                    result["sentiment"] = {**sentiment, "actual": actual,
                                           "correct": sentiment["label"] == actual}
            if move is not None and row["actual"] is not None:
                result["gift_only_correct"] = gift_gap["label"] == row["actual"]
            results.append(result)
    return results


def run():
    start = HOLDOUT_END - timedelta(days=2 * SESSION_COUNT)
    daily = replay.cash_history(start, HOLDOUT_END)
    history = overview.nifty_history(0)
    if history is None:
        raise RuntimeError("NIFTY daily history is required")
    days = sorted(set(daily) | {day for day in history.index if start <= day <= HOLDOUT_END})
    if len(days) <= SESSION_COUNT:
        raise RuntimeError("Insufficient sessions for the fixed holdout")
    previous, *sessions = days[-SESSION_COUNT - 1:]
    # The current holiday endpoint may omit the prior calendar year.
    # A weekday absent from both cash histories is treated as a non-session.
    observed = set(days)
    holidays = market.holidays() | {
        day.isoformat()
        for offset in range((HOLDOUT_END - start).days + 1)
        if (day := start + timedelta(days=offset)).weekday() < 5 and day not in observed
    }
    gifts = replay.candles(overview.GIFT, "minutes/5", previous, HOLDOUT_END)
    rows = evaluate_holdout(daily, sessions, previous, gifts, history, holidays)
    paired = [row for row in rows if "gift_only_correct" in row and "outlook" in row]
    report = {
        "start": sessions[0].isoformat(), "end": sessions[-1].isoformat(), "sessions": len(rows),
        "decision_ist": "09:14", "gift_available": sum(row["gift_available"] for row in rows),
        "inputs": ["NIFTY daily history", "timestamped Upstox GIFT NIFTY candles"],
        "omitted_inputs": ["point-in-time regional quote changes", "point-in-time FII/DII flows",
                           "archived published GIFT quotes", "live domestic quotes in pre-open replay"],
        "outlook_target": "NIFTY open vs previous close, ±0.25%",
        "sentiment_target": "NIFTY close vs same-session open, ±0.25%",
        "outlook": accuracy_summary(rows, "outlook"), "sentiment": accuracy_summary(rows, "sentiment"),
        "paired_gift_baseline": {"sessions": len(paired), "outlook_correct": sum(row["outlook"]["correct"] for row in paired),
                                 "gift_only_correct": sum(row["gift_only_correct"] for row in paired)},
    }
    replay.save_report({**report, "rows": rows}, OUTPUT)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    run()
