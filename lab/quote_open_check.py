"""Collect and reconcile the opening 15 minutes of Upstox panel delivery."""
import json
import sys
import time
from collections import defaultdict
from datetime import date, datetime, time as hour
from statistics import median
from threading import Lock

from sx import market
from .setup_open_report import records

PANELS = ("holdings", "watchlist", "smart", "sector")
LOCK = Lock()


def bounds(day):
    return [datetime.combine(day, value, market.IST) for value in (hour(9, 15), hour(9, 30))]


def capture(panel, stage, feed_at, *, shown_at=None, visible=False):
    now = market.now_ist()
    start, end = bounds(now.date())
    if not start <= now < end:
        return False
    feed_at = float(feed_at)
    if not start.timestamp() <= feed_at <= now.timestamp() + 2:
        return False
    row = {"panel": panel, "stage": stage, "feed_at": feed_at, "received_at": now.timestamp()}
    if shown_at is not None:
        shown_at = float(shown_at)
        if not feed_at - 2 < shown_at < now.timestamp() + 2:
            return False
        row.update(shown_at=shown_at, visible=visible)
    with LOCK, (market.DATA / f"quote-open-samples-{now.date()}.jsonl").open("a") as stream:
        stream.write(json.dumps(row, allow_nan=False) + "\n")
    return True


def summarize(day, now):
    start, end = bounds(day)
    broker, browser = defaultdict(set), defaultdict(dict)
    for row in records(market.DATA / f"quote-open-samples-{day}.jsonl"):
        panel, tick = row["panel"], row["feed_at"]
        if row["stage"] == "sent":
            broker[panel].add(tick)
        else:
            previous = browser[panel].get(tick)
            if previous is None or row["shown_at"] < previous["shown_at"]:
                browser[panel][tick] = row
    result = {}
    stop = min(end, now).timestamp()
    for panel in PANELS:
        rendered = sorted(browser[panel].values(), key=lambda row: row["shown_at"])
        lag = [max(0, row["shown_at"] - row["feed_at"]) * 1000 for row in rendered]
        marks = [start.timestamp(), *(min(stop, row["shown_at"]) for row in rendered), stop]
        gaps = [{"after": datetime.fromtimestamp(a, market.IST).isoformat(), "seconds": round(b-a, 3)}
                for a,b in zip(marks, marks[1:]) if b-a > 5]
        result[panel] = {
            "sent": len(broker[panel]), "rendered": len(rendered),
            "visible_renders": sum(row["visible"] for row in rendered),
            "sent_without_render": len(broker[panel] - browser[panel].keys()),
            "median_display_lag_ms": round(median(lag),1) if lag else None,
            "max_display_lag_ms": round(max(lag),1) if lag else None,
            "display_gaps_over_5s": gaps,
        }
    return {"date": str(day), "start": start.isoformat(), "end": end.isoformat(),
            "updated_at": now.isoformat(), "complete": now >= end, "feeds": result}


def main(day):
    start, end = bounds(day)
    output = market.DATA / f"quote-opening-{day}.json"
    while True:
        now = market.now_ist()
        temp = output.with_suffix(".tmp")
        temp.write_text(json.dumps(summarize(day, now), indent=2) + "\n")
        temp.replace(output)
        if now >= end:
            return
        time.sleep(min(30 if now >= start else 900,
                       ((end if now >= start else start) - now).total_seconds()))


if __name__ == "__main__":
    main(date.fromisoformat(sys.argv[1]))
