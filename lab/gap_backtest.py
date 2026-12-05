"""Replay the GIFT NIFTY opening-gap rule with a fixed pre-open decision time."""
import argparse
import json
from collections import Counter
from datetime import date, datetime, time, timedelta
from urllib.parse import quote

from sx import market
from . import upstox_market as up
from .market_overview import BENCHMARKS, GIFT, THRESHOLD, gap_label, index_quotes

OUTPUT = market.DATA / "nifty_gap_backtest.json"
HOLDOUT_OUTPUT = market.DATA / "nifty_gap_band_holdout.json"
WINDOWS_OUTPUT = market.DATA / "nifty_gap_windows.json"
SESSION_COUNT = 30
DECISION = time(9, 14)
GIFT_DELAY = timedelta(seconds=BENCHMARKS["GIFT NIFTY"][1])
BAR = timedelta(minutes=5)
MAX_AGE = GIFT_DELAY + timedelta(minutes=5)
LABELS = ("Gap up", "Gap down", "Flat")


def candles(key, interval, start, end):
    key = quote(key, safe="")
    rows = {}
    while start <= end:
        first = max(start, end - timedelta(days=26)) if interval == "minutes/5" else start
        path = f"/v3/historical-candle/{key}/{interval}/{end}/{first}"
        for row in up.request(path)["candles"]:
            stamp = datetime.fromisoformat(row[0]).astimezone(market.IST)
            rows[stamp] = row
        end = first - timedelta(days=1)
    return rows


def evaluate(daily, gift, sessions, previous):
    gift_sessions = {}
    for stamp, row in sorted(gift.items()):
        if row[4] > 0:
            gift_sessions.setdefault(stamp.date(), []).append((stamp + BAR, row[4]))
    rows = []
    for day in sessions:
        decision = datetime.combine(day, DECISION, market.IST)
        eligible = [
            (end, price) for end, price in gift_sessions.get(day, ())
            if GIFT_DELAY <= decision - end <= MAX_AGE
        ]
        base_at = datetime.combine(previous, time(15, 30), market.IST)
        base = dict(gift_sessions.get(previous, ())).get(base_at)
        previous_close = daily[previous][4] if previous in daily else None
        actual_open = daily[day][1] if day in daily else None
        actual_pct = 100 * (actual_open / previous_close - 1) if actual_open and previous_close else None
        as_of, price = eligible[-1] if eligible else (None, None)
        predicted_pct = 100 * (price / base - 1) if base and price else None
        predicted = gap_label(predicted_pct) if predicted_pct is not None else None
        actual = gap_label(actual_pct) if actual_pct is not None else None
        rows.append({
            "date": day.isoformat(), "previous_session": previous.isoformat(),
            "previous_close": previous_close, "nifty_open": actual_open,
            "gift_cash_close": base, "gift_preopen": price,
            "gift_bar_end": as_of.isoformat() if as_of else None,
            "predicted_pct": predicted_pct, "predicted": predicted,
            "actual_pct": actual_pct, "actual": actual,
            "correct": predicted == actual if predicted and actual else None,
            "missing": [label for value, label in (
                (base, "GIFT cash-close candle"), (price, "GIFT pre-open candle"),
                (previous_close, "NIFTY prior close"), (actual_open, "NIFTY open"),
            ) if value is None],
        })
        previous = day
    scored = [row for row in rows if row["correct"] is not None]
    actual_counts = Counter(row["actual"] for row in scored)
    correct = sum(row["correct"] for row in scored)
    return {
        "start": sessions[0].isoformat(), "end": sessions[-1].isoformat(),
        "sessions": len(sessions), "decision_time": DECISION.strftime("%H:%M"), "threshold_pct": THRESHOLD,
        "scored": len(scored), "correct": correct,
        "accuracy": correct / len(scored) if scored else None,
        "flat_baseline_accuracy": actual_counts["Flat"] / len(scored) if scored else None,
        "confusion": {predicted: {actual: sum(row["predicted"] == predicted and row["actual"] == actual
                                            for row in scored) for actual in LABELS} for predicted in LABELS},
        "rows": rows,
    }


def score_bands(rows, bands):
    eligible = []
    for row in rows:
        prediction = row["predicted_pct"]
        if prediction is None:
            continue
        decision = datetime.combine(date.fromisoformat(row["date"]), DECISION, market.IST)
        candle = datetime.fromisoformat(row["gift_bar_end"])
        if candle.astimezone(market.IST).date() != decision.date() or not GIFT_DELAY <= decision - candle <= MAX_AGE:
            raise ValueError(f"Invalid GIFT NIFTY candle cutoff for {row['date']}.")
        if row["actual_pct"] is not None:
            eligible.append((prediction, row["actual_pct"]))
    results = []
    for band in bands:
        fixed = sum(gap_label(pred, band) == gap_label(actual) for pred, actual in eligible)
        matched = sum(gap_label(pred, band) == gap_label(actual, band) for pred, actual in eligible)
        results.append({"threshold_pct": band, "fixed_correct": fixed, "matched_correct": matched})
    return {"sessions": len(rows), "scored": len(eligible), "results": results}


def flat_band_comparison(earlier_inputs):
    """Reclassify saved percentages without changing the sessions or input candles."""
    earlier = json.loads(WINDOWS_OUTPUT.read_text())["windows"]
    reports = [*earlier, earlier_inputs, json.loads(OUTPUT.read_text())]
    dates = [row["date"] for report in reports for row in report["rows"]]
    if (len(reports) != 5 or any(len(report["rows"]) != SESSION_COUNT for report in reports)
            or dates != sorted(set(dates))):
        raise ValueError("The saved reports must contain five ordered, non-overlapping 30-session windows.")
    bands = (0.15, THRESHOLD, 0.35)

    windows = [{"start": report["start"], "end": report["end"], **score_bands(report["rows"], bands)} for report in reports]
    return {
        "decision_time": DECISION.strftime("%H:%M"), "baseline_threshold_pct": THRESHOLD,
        "bands": bands, "windows": windows, "total": score_bands([row for report in reports for row in report["rows"]], bands),
    }


def cash_history(start, end):
    raw = candles(BENCHMARKS["NIFTY"][0], "days/1", start, end)
    return {stamp.date(): row for stamp, row in raw.items()}


def session_dates(daily, start, end):
    holidays = market.holidays()
    # Retain scheduled sessions even if a vendor candle is missing, and include recorded special sessions.
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    return [day for day in days if market.is_trading_day(day, holidays) or day in daily]


def save_report(report, output):
    temp = output.with_suffix(".tmp")
    temp.write_text(json.dumps(report, indent=2, allow_nan=False))
    temp.replace(output)


def build_windows(before, count):
    end = before - timedelta(days=1)
    total = count * SESSION_COUNT
    start = end - timedelta(days=2 * total + 30)
    daily = cash_history(start, end)
    days = session_dates(daily, start, end)
    if len(days) <= total:
        raise RuntimeError(f"Insufficient sessions for {count} windows before {before}.")
    days = days[-total - 1:]
    gift = candles(GIFT, "minutes/5", days[0], days[-1])
    windows = []
    for offset in range(0, total, SESSION_COUNT):
        previous = days[offset]
        sessions = days[offset + 1:offset + 1 + SESSION_COUNT]
        report = evaluate(daily, gift, sessions, previous)
        windows.append(report)
        print({key: report[key] for key in ("start", "end", "sessions", "scored", "correct", "accuracy",
                                           "flat_baseline_accuracy")}, flush=True)
    return windows


def run_windows(before):
    save_report({"before": before.isoformat(), "windows": build_windows(before, 3)}, WINDOWS_OUTPUT)


def run_band_holdout():
    tested = json.loads(WINDOWS_OUTPUT.read_text())["windows"]
    before = min(date.fromisoformat(window["start"]) for window in tested)
    report, = build_windows(before, 1)
    bands = (THRESHOLD, 0.35)
    result = {
        "before": before.isoformat(), "bands": bands, "decision_time": report["decision_time"],
        "baseline_threshold_pct": THRESHOLD, "rows": report["rows"], "windows": [{
            "start": report["start"], "end": report["end"], **score_bands(report["rows"], bands),
        }],
    }
    save_report(result, HOLDOUT_OUTPUT)
    print(result["windows"][0], flush=True)


def run():
    now = market.now_ist()
    last = now.date() if now.time() >= time(15, 30) else now.date() - timedelta(days=1)
    start = last - timedelta(days=65)
    daily = cash_history(start, last)
    # Upstox may publish its quote before rolling that session into daily history.
    if last not in daily:
        quote_row = index_quotes().get("NIFTY", {})
        stamp = quote_row.get("time")
        if stamp and quote_row.get("open") and quote_row.get("price"):
            stamp = datetime.fromisoformat(stamp)
            if stamp.date() == last and stamp.time() >= time(15, 30):
                daily[last] = [stamp.isoformat(), quote_row["open"], None, None, quote_row["price"]]
    days = session_dates(daily, start, last)
    if len(days) <= SESSION_COUNT or not any(day < days[-SESSION_COUNT] for day in daily):
        raise RuntimeError("Insufficient NIFTY history to establish the 30-session window.")
    gift = candles(GIFT, "minutes/5", days[-SESSION_COUNT - 1], last)
    report = evaluate(daily, gift, days[-SESSION_COUNT:], days[-SESSION_COUNT - 1])
    save_report(report, OUTPUT)
    print({key: report[key] for key in ("start", "end", "sessions", "scored", "correct", "accuracy",
                                       "flat_baseline_accuracy", "confusion")}, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--band-holdout", action="store_true", help="Run the fresh 30-session flat-band holdout.")
    mode.add_argument("--before", type=date.fromisoformat, help="Run three 30-session windows before this date.")
    args = parser.parse_args()
    if args.band_holdout:
        run_band_holdout()
    elif args.before:
        run_windows(args.before)
    else:
        run()
