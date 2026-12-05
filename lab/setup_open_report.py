"""Summarize one session's opening-range scanner and Personal Space display evidence."""
import json
import sys
import time
from collections import Counter
from datetime import date, datetime, time as clock

from sx import market

SYMBOLS = ("NIFTY", "SENSEX")


def records(path):
    try:
        with path.open() as stream:
            for line in stream:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except FileNotFoundError:
        return


def report(day, now, end):
    scans = list(records(market.DATA / f"intraday-setups-{day}.jsonl"))
    displays = list(records(market.DATA / f"personal-options-display-{day}.jsonl"))
    indices = {}
    for symbol in SYMBOLS:
        items = [row for row in scans if row.get("symbol") == symbol and row.get("strategy") == "opening-range"]
        candidates = [row for row in items if row.get("status") == "setup"]
        matches = [row for row in displays if row.get("matched") and row["scanner"]["symbol"] == symbol
                   and row["scanner"]["strategy"] == "opening-range"]
        first = candidates[0] if candidates else None
        visible = next((row for row in matches if row["visible"]), None)
        indices[symbol] = {
            "scanner_statuses": dict(Counter(row["status"] for row in items)),
            "first_qualifying_scan": first,
            "first_matching_render": matches[0] if matches else None,
            "first_visible_matching_render": visible,
        }
    return {"date": day.isoformat(), "updated_at": now.isoformat(), "complete": now >= end,
            "strategy": "opening-range", "indices": indices}


def main(day):
    end = datetime.combine(day, clock(15, 35), market.IST)
    opening = datetime.combine(day, clock(9, 15), market.IST)
    output = market.DATA / f"personal-options-opening-{day}.json"
    while True:
        now = market.now_ist()
        temporary = output.with_suffix(".tmp")
        temporary.write_text(json.dumps(report(day, now, end), indent=2) + "\n")
        temporary.replace(output)
        if now >= end:
            return
        time.sleep(min(60, (end - now).total_seconds()) if now >= opening
                   else min(900, (opening - now).total_seconds()))


if __name__ == "__main__":
    main(date.fromisoformat(sys.argv[1]))
