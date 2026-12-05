"""Record forward GIFT NIFTY forecasts before the cutoff and score cash opens."""
import json
from datetime import datetime, time as clock, timedelta
from functools import lru_cache
from threading import Lock
from time import sleep, monotonic
from urllib.parse import quote

from sx import market
from . import gap_backtest as gap
from . import market_overview as overview
from . import upstox_market as up

OUTPUT = market.DATA / "nifty_gap_forward.json"
BANDS = (overview.THRESHOLD, overview.LIVE_GAP_THRESHOLD)
PREPARE = clock(9, 12)
OPEN = clock(9, 15)
LOCK = Lock()


def read():
    try:
        return json.loads(OUTPUT.read_text())
    except FileNotFoundError:
        return None


def status():
    with LOCK:
        data = read()
    rows = list((data or {}).get("sessions", {}).values())
    scored = [row for row in rows if row["predictions"] and row.get("actual_label")]
    return {
        "tracking_from": data["from"] if data else None,
        "decision_time": gap.DECISION.strftime("%H:%M"),
        "actual_band": overview.THRESHOLD, "live_band": overview.LIVE_GAP_THRESHOLD,
        "sessions": len(rows), "captured": sum(bool(row["predictions"]) for row in rows),
        "scored": len(scored),
        "bands": [{
            "threshold": band,
            "correct": sum(row["predictions"][f"{band:.2f}"] == row["actual_label"] for row in scored),
        } for band in BANDS],
        "rows": sorted(rows, key=lambda row: row["date"], reverse=True),
    }


@lru_cache(maxsize=4)
def prior_cash(day):
    end = day - timedelta(days=1)
    start = end - timedelta(days=14)
    daily = gap.cash_history(start, end)
    dates = gap.session_dates(daily, start, end)
    if not dates:
        raise ValueError("Prior NIFTY cash session unavailable")
    return dates[-1]


def prepare(now, *, clock_now=market.now_ist):
    day = now.date()
    cutoff = datetime.combine(day, gap.DECISION, market.IST)
    previous = prior_cash(day)
    reference = overview.gift_at_cash_close(previous, int(monotonic() // 60))
    if not reference:
        return None
    path = f"/v3/historical-candle/intraday/{quote(overview.GIFT, safe='')}/minutes/5"
    candles = up.request(path)["candles"]
    received = clock_now()
    if received > cutoff or received.date() != day:
        return None
    eligible = {}
    for row in candles:
        end = datetime.fromisoformat(row[0]).astimezone(market.IST) + gap.BAR
        if (end.date() == day and end + gap.GIFT_DELAY <= received
                and cutoff - end <= gap.MAX_AGE and row[4] > 0):
            eligible[end] = row[4]
    if not eligible:
        return None
    end = max(eligible)
    price = eligible[end]
    move = 100 * (price / reference - 1)
    return {
        "observed_at": received.isoformat(), "gift_bar_end": end.isoformat(),
        "previous_session": previous.isoformat(), "gift_cash_close": reference,
        "gift_preopen": price, "predicted_pct": move,
        "predictions": {f"{band:.2f}": overview.gap_label(move, band) for band in BANDS},
    }


def finalize(data, now, holidays, candidate):
    """Create at most one immutable forecast record per elapsed scheduled cutoff."""
    sessions = data["sessions"]
    day = datetime.fromisoformat(data["from"]).date()
    changed = False
    while day <= now.date():
        key = day.isoformat()
        cutoff = datetime.combine(day, gap.DECISION, market.IST)
        if cutoff <= now and key not in sessions and market.is_trading_day(day, holidays):
            row = {"date": key, "cutoff": cutoff.isoformat(), "predictions": {},
                   "prediction_status": "No eligible pre-open candle captured by cutoff"}
            if candidate and day == now.date():
                observed = datetime.fromisoformat(candidate["observed_at"])
                candle_end = datetime.fromisoformat(candidate["gift_bar_end"])
                if observed.date() == day and candle_end + gap.GIFT_DELAY <= observed <= cutoff:
                    row.update(candidate, prediction_status="Captured", recorded_at=now.isoformat())
            sessions[key] = row
            changed = True
        day += timedelta(days=1)
    return changed


def set_actual(row, opening, previous, source, now):
    if not opening or not previous:
        return False
    move = 100 * (opening / previous - 1)
    row.update(nifty_open=opening, nifty_previous_close=previous, actual_pct=move,
               actual_label=overview.gap_label(move), actual_source=source, actual_recorded_at=now.isoformat())
    return True


def settle(data, now):
    pending = [row for row in data["sessions"].values() if not row.get("actual_label")]
    if not pending:
        return False
    today = now.date().isoformat()
    changed = False
    older = [row for row in pending if row["date"] < today]
    if older:
        first = min(datetime.fromisoformat(row["date"]).date() for row in older)
        last = now.date() - timedelta(days=1)
        daily = gap.cash_history(first - timedelta(days=14), last)
        days = gap.session_dates(daily, first - timedelta(days=14), last)
        previous_days = dict(zip(days[1:], days))
        for row in older:
            day = datetime.fromisoformat(row["date"]).date()
            if day in daily and previous_days.get(day) in daily:
                changed |= set_actual(row, daily[day][1], daily[previous_days[day]][4], "Upstox daily candle", now)
    current = next((row for row in pending if row["date"] == today), None)
    if current and now.time() >= OPEN:
        try:
            quote_row = overview.index_quotes(("NIFTY",))["NIFTY"]
            stamp = quote_row["time"]
            if stamp and datetime.fromisoformat(stamp) >= datetime.combine(now.date(), OPEN, market.IST):
                changed |= set_actual(current, quote_row["open"], quote_row["previous"], "Upstox NIFTY opening quote", now)
        except (OSError, overview.ConnectionError, ValueError, KeyError):
            pass
    return changed


def run():
    now = market.now_ist()
    with LOCK:
        data = read()
        if data is None:
            start = now.date() + timedelta(days=now.time() >= gap.DECISION)
            data = {"from": start.isoformat(), "sessions": {}}
            gap.save_report(data, OUTPUT)
    candidate = None
    dirty = False
    next_settlement = 0
    holidays = set()
    next_calendar_refresh = 0
    while True:
        now = market.now_ist()
        try:
            tick = monotonic()
            if tick >= next_calendar_refresh:
                holidays = market.holidays()
                next_calendar_refresh = tick + 3600
            if PREPARE <= now.time() < gap.DECISION and market.is_trading_day(now.date(), holidays):
                fresh = prepare(now)
                if fresh:
                    candidate = fresh
            else:
                dirty |= finalize(data, now, holidays, candidate)
                candidate = None
                if dirty:
                    with LOCK:
                        gap.save_report(data, OUTPUT)
                    dirty = False
                if tick >= next_settlement:
                    next_settlement = tick + 60
                    dirty |= settle(data, now)
                    if dirty:
                        with LOCK:
                            gap.save_report(data, OUTPUT)
                        dirty = False
        except (OSError, overview.ConnectionError, ValueError, KeyError) as error:
            print(f"NIFTY gap tracking: {type(error).__name__}: {error}", flush=True)
        if PREPARE <= now.time() < gap.DECISION:
            current = market.now_ist()
            seconds_to_cutoff = (datetime.combine(now.date(), gap.DECISION, market.IST) - current).total_seconds()
            sleep(max(0, min(3, seconds_to_cutoff)))
        else:
            sleep(3 if gap.DECISION <= now.time() < OPEN else 10)
