"""Compare fixed opening-gap rules on the 30 sessions preceding the latest report."""
import json
import re
from bisect import bisect_right
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from statistics import mean

from sx import market
from . import gap_backtest as gap
from .market_overview import GIFT, GLOBAL, gap_label

OUTPUT = market.DATA / "nifty_gap_inputs_backtest.json"
FLOW_ARCHIVE = "https://tbtflow.com/daily/fii-dii/"
RULES = {
    "gift": "GIFT NIFTY only",
    "global": "GIFT + global indices",
    "flows": "GIFT + FII/DII",
    "combined": "GIFT + global indices + FII/DII",
}
WEIGHTS = {"gift": 2, "global": 1, "flows": 0.2}


def archived_flows(day):
    """Accept only dated provisional reports with no later reported modification date."""
    url = FLOW_ARCHIVE + day
    try:
        html = market.get(url, 8).decode()
    except OSError:
        return None
    dates = re.findall(r'"date(?:Published|Modified)"\s*:\s*"([^"]+)"', html)
    if len(dates) != 2 or any(stamp != day for stamp in dates):
        return None
    table = re.search(r"<table\b[^>]*>.*?</table>", html, re.S | re.I)
    if not table:
        return None
    rows = {}
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table[0], re.S | re.I):
        cells = [re.sub(r"<[^>]*>", "", cell).strip()
                 for cell in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S | re.I)]
        if len(cells) != 4 or cells[0] not in ("FII", "DII"):
            continue
        numbers = [re.search(r"₹\s*([\d,.]+)", value) for value in cells[1:]]
        if not all(numbers) or not any(sign in cells[3] for sign in ("▲", "▼")):
            continue
        buy, sell, net = (float(value[1].replace(",", "")) for value in numbers)
        rows[cells[0]] = {"buy": buy, "sell": sell, "net": -net if "▼" in cells[3] else net}
    if len(rows) != 2:
        return None
    turnover = sum(row["buy"] + row["sell"] for row in rows.values())
    if not turnover:
        return None
    imbalance = 100 * sum(row["net"] for row in rows.values()) / turnover
    return {"date": day, "source": url, "rows": rows, "score": max(-1, min(1, imbalance))}


def load_global(start, end):
    def one_market(item):
        name, (key, delay, region) = item
        bars = gap.candles(key, "minutes/5", start, end)
        points = [(stamp + gap.BAR + timedelta(seconds=delay), stamp + gap.BAR, row[4])
                  for stamp, row in sorted(bars.items()) if row[4] > 0]
        return name, (region, [point[0] for point in points], points)

    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(pool.map(one_market, GLOBAL.items()))


def global_cue(series, anchor, decision):
    changes, regions = {}, defaultdict(list)
    for name, (region, available, points) in series.items():
        first = bisect_right(available, anchor) - 1
        last = bisect_right(available, decision) - 1
        if first < 0 or last <= first:
            continue
        _, base_end, base = points[first]
        _, recent_end, price = points[last]
        if anchor - base_end > timedelta(hours=36) or decision - recent_end > timedelta(hours=36):
            continue
        move = 100 * (price / base - 1)
        changes[name] = {"pct": move, "bar_end": recent_end.isoformat(),
                         "baseline_bar_end": base_end.isoformat(), "available_by": available[last].isoformat()}
        regions[region].append(move)
    score = mean(map(mean, regions.values())) if len(changes) >= 3 and len(regions) >= 2 else None
    return score, changes


def compare(row, series, flows):
    day = date.fromisoformat(row["date"])
    previous = date.fromisoformat(row["previous_session"])
    anchor = datetime.combine(previous, time(15, 30), market.IST)
    decision = datetime.combine(day, gap.DECISION, market.IST)
    global_pct, global_details = global_cue(series, anchor, decision)
    prior_flow = flows.get(previous.isoformat()) if previous < day else None
    scores = {"gift": row["predicted_pct"], "global": global_pct, "flows": prior_flow["score"] if prior_flow else None}
    variants = {"gift": ("gift",), "global": ("gift", "global"), "flows": ("gift", "flows"),
                "combined": ("gift", "global", "flows")}
    predictions = {}
    for rule, names in variants.items():
        if any(scores[name] is None for name in names):
            predictions[rule] = None
            continue
        score = sum(scores[name] * WEIGHTS[name] for name in names) / sum(WEIGHTS[name] for name in names)
        predictions[rule] = {"label": gap_label(score), "score": score}
    return {**row, "predictions": predictions, "global_cue": global_pct,
            "global_bars": global_details, "institutional_flow": prior_flow}


def summarize(rows):
    common = [row for row in rows if row["actual"] and all(row["predictions"].values())]
    outcomes = {}
    for key, label in RULES.items():
        scored = [row for row in rows if row["actual"] and row["predictions"][key]]
        correct = sum(row["predictions"][key]["label"] == row["actual"] for row in common)
        baseline_correct = sum(row["predictions"]["gift"]["label"] == row["actual"] for row in common)
        outcomes[key] = {
            "label": label, "available": len(scored), "correct": correct,
            "accuracy": correct / len(common) if common else None,
            "delta": (correct - baseline_correct) / len(common) if common else None,
        }
    return {"common_sessions": len(common), "models": outcomes,
            "full_gift_accuracy": (sum(row["correct"] is True for row in rows) /
                                   sum(row["correct"] is not None for row in rows)
                                   if any(row["correct"] is not None for row in rows) else None)}


def run():
    latest = json.loads(gap.OUTPUT.read_text())
    end = date.fromisoformat(latest["start"]) - timedelta(days=1)
    start = end - timedelta(days=65)
    daily = gap.cash_history(start, end)
    days = gap.session_dates(daily, start, end)
    if len(days) <= gap.SESSION_COUNT:
        raise RuntimeError("Insufficient sessions before the latest backtest window.")
    prior, *sessions = days[-gap.SESSION_COUNT - 1:]
    gift = gap.candles(GIFT, "minutes/5", prior, end)
    baseline = gap.evaluate(daily, gift, sessions, prior)
    series = load_global(prior - timedelta(days=4), end)
    dates = [row["previous_session"] for row in baseline["rows"]]
    with ThreadPoolExecutor(max_workers=4) as pool:
        flows = dict(zip(dates, pool.map(archived_flows, dates)))
    rows = [compare(row, series, flows) for row in baseline["rows"]]
    metrics = summarize(rows)
    result = {
        "start": baseline["start"], "end": baseline["end"], "sessions": len(rows),
        "decision_time": baseline["decision_time"], "threshold_pct": gap.THRESHOLD,
        "weights": WEIGHTS, **metrics, "rows": rows,
    }
    temp = OUTPUT.with_suffix(".tmp")
    temp.write_text(json.dumps(result, indent=2, allow_nan=False))
    temp.replace(OUTPUT)
    print(result["start"], result["end"], metrics, flush=True)


if __name__ == "__main__":
    run()
