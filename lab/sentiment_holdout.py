"""Test the pre-open sentiment rule with archived global moves and institutional flows."""
from datetime import date, datetime, time, timedelta
import csv
from io import StringIO
import json
from unittest.mock import patch

from sx import market
from . import gap_backtest as replay, gap_inputs_backtest as inputs, market_overview as overview
from .overview_holdout import accuracy_summary

END = date(2025, 10, 31)
SESSIONS = 30
OUTPUT = market.DATA / "sentiment_global_flow_holdout.json"
FLOW_SOURCE = "https://fii.markets/api/v1/fii-dii/daily"


def flow_history(start):
    archive = market.get(f"{FLOW_SOURCE}?from={start}&to={END}&format=csv", 12).decode()
    return {
        row["date"]: {
            "FII/FPI": {"date": row["date"], "net": float(row["fpi_nse"])},
            "DII": {"date": row["date"], "net": float(row["dii"])},
        }
        for row in csv.DictReader(StringIO(archive)) if row["fpi_nse"] and row["dii"]
    }


def run():
    start = END - timedelta(days=65)
    daily = replay.cash_history(start, END)
    days = sorted(daily)
    if len(days) <= SESSIONS:
        raise RuntimeError("Insufficient cash history for the holdout")
    previous, *sessions = days[-SESSIONS - 1:]
    start = previous - timedelta(days=5)
    gifts = replay.candles(overview.GIFT, "minutes/5", previous, END)
    regional = inputs.load_global(start, END)
    flows = flow_history(start)
    cash = replay.evaluate(daily, gifts, sessions, previous)
    history = overview.nifty_history(0)
    if history is None:
        raise RuntimeError("NIFTY daily history is required")
    variant_names = ("combined", "without_flows", "without_global_or_flows")
    rows = []
    for item in cash["rows"]:
        day = date.fromisoformat(item["date"])
        prior = date.fromisoformat(item["previous_session"])
        decision = datetime.combine(day, replay.DECISION, market.IST)
        anchor = datetime.combine(prior, time(15, 30), market.IST)
        _, region_data = inputs.global_cue(regional, anchor, decision)
        quotes = {name: {"change_pct": info["pct"], "time": info["bar_end"]}
                  for name, info in region_data.items()}
        flow = flows.get(prior.isoformat(), {})
        gap = {"pct": item["predicted_pct"]}
        target_move = 100 * (daily[day][4] / daily[day][1] - 1)
        target = {"Gap up": "Bullish", "Gap down": "Bearish", "Flat": "Neutral"}[overview.gap_label(target_move)]
        row = {"date": day.isoformat(), "actual_move_pct": target_move,
               "regional_bars": region_data, "prior_session_flows": flow, "gift_pct": gap["pct"]}
        with patch.object(overview, "completed_cash_session", return_value=prior), patch.object(
                overview, "nifty_history", return_value=history):
            structure = overview.nifty_structure(decision, {}, 0)
            for key in variant_names:
                quote_rows = {} if key == "without_global_or_flows" else quotes
                signal = overview.sentiment(decision, quote_rows, flow, "pre-open", gap, structure,
                                             score_flows=key == "combined")
                if "confidence" in signal:
                    row[key] = {**signal, "actual": target, "correct": signal["label"] == target}
        row["neutral_correct"] = target == "Neutral"
        rows.append(row)
    paired = [row for row in rows if all(key in row for key in variant_names)]
    report = {
        "start": sessions[0].isoformat(), "end": END.isoformat(), "decision_ist": "09:14",
        "target": "NIFTY close vs same-session open, ±0.25% neutral",
        "global_method": "Available Upstox 5-minute candle moves since previous NSE close, with provider delay",
        "flow_method": "Prior cash session NSE category net flows compiled by FII Markets; vintage not independently verified",
        "flow_source": FLOW_SOURCE, "sessions": len(rows), "matched_sessions": len(paired),
        "flow_sessions": sum(bool(row["prior_session_flows"]) for row in paired),
        "global_sessions": sum("regional indices" in row["combined"]["note"] for row in paired),
        "neutral_correct": sum(row["neutral_correct"] for row in paired),
        **{key: accuracy_summary(paired, key) for key in variant_names},
    }
    replay.save_report({**report, "rows": rows}, OUTPUT)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    run()
