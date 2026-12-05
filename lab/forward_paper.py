"""One frozen NIFTY forward paper trial. Market-data requests only."""
import json
import time
from datetime import date, datetime, time as clock, timedelta
from functools import lru_cache
from urllib.parse import urlencode

import pandas as pd
from urllib3.exceptions import HTTPError

from sx import market
from . import intraday_setups as rules, setup_replay as replay, upstox_market as up

FILE = market.DATA / "nifty_adx25_forward_paper.json"
CONFIG = {
    "version": 1, "symbol": "NIFTY", "sessions": 30, "opening_minutes": 15,
    "adx": 25, "entry_start": "09:35", "entry_end": "11:30", "exit_time": "15:20",
    "capital": 500000, "drawdown_limit": 10000, "lots": 1, "target": "T1",
    "brokerage": 20, "slippage": 0.5,
}
START, END, EXIT, CLOSE = (clock.fromisoformat(value) for value in ("09:35", "11:30", "15:20", "15:30"))
BAR = pd.Timedelta(minutes=5)


def read():
    try:
        return json.loads(FILE.read_text())
    except FileNotFoundError:
        return None


def save(data):
    temporary = FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, allow_nan=False), encoding="utf-8")
    temporary.replace(FILE)


def initial(now):
    start = now.date() + timedelta(days=now.time() >= START)
    return {
        "config": CONFIG.copy(), "from": start.isoformat(), "days": {}, "position": None,
        "trades": [], "scans": [], "halt": None, "net": 0, "peak": 0, "drawdown": 0,
    }


def stats():
    data = read()
    if data is None:
        return {"config": CONFIG, "status": "Initializing"}
    days = data["days"]
    finished = [row for row in days.values() if row["status"] != "Running"]
    return {
        **{key: data[key] for key in ("config", "from", "position", "halt", "net", "drawdown")},
        "status": "Halted" if data["halt"] else "Complete" if len(finished) >= CONFIG["sessions"]
        else "Running" if days else "Waiting for first session",
        "completed": len(finished), "covered": sum(row["status"] == "Complete" for row in finished),
        "frequency_days": sum(5 <= row["trades"] <= 10 for row in finished),
        "closed_trades": len(data["trades"]), "days": list(reversed(list(days.values()))),
    }


def update_calendar(data, now, holidays):
    """Account for elapsed scheduled sessions, including sessions missed while offline."""
    day = date.fromisoformat(data["from"])
    if data["position"] and (data["position"]["date"] != now.date().isoformat() or now.time() >= CLOSE):
        data["halt"] = "Open paper position has no observable same-day exit."
    while day <= now.date() and not data["halt"]:
        key = day.isoformat()
        if market.is_trading_day(day, holidays) and (day < now.date() or now.time() >= START):
            if key not in data["days"] and len(data["days"]) < CONFIG["sessions"]:
                data["days"][key] = {"date": key, "status": "Running", "net": 0, "trades": 0, "scans": 0}
            row = data["days"].get(key)
            if row and row["status"] == "Running" and (day < now.date() or now.time() >= CLOSE):
                row["status"] = "Complete" if row["scans"] == 23 else "Partial" if row["scans"] else "Missed"
        day += timedelta(days=1)


def close_position(data, bid, now):
    position = data["position"]
    if now.time() < EXIT and position["stop"] < bid < position["target"]:
        return
    lot = position["lot_size"]
    fill = round(max(position["tick"], bid - CONFIG["slippage"]), 2)
    cost = rules.fees("NIFTY", position["entry"], lot, now.date(), "buy")
    cost += rules.fees("NIFTY", fill, lot, now.date(), "sell")
    net = round((fill - position["entry"]) * lot - cost, 2)
    data["trades"].append({**position, "exit_at": now.isoformat(), "exit": fill,
                           "fees": round(cost, 2), "net": net,
                           "reason": "Timed exit" if now.time() >= EXIT else "Stop" if bid <= position["stop"] else "T1"})
    row = data["days"][position["date"]]
    row["net"] = round(row["net"] + net, 2)
    row["trades"] += 1
    data["position"] = None
    data["net"] = round(data["net"] + net, 2)
    data["peak"] = max(data["peak"], data["net"])
    data["drawdown"] = round(max(data["drawdown"], data["peak"] - data["net"]), 2)
    if data["drawdown"] >= CONFIG["drawdown_limit"]:
        data["halt"] = "Preset realized drawdown limit reached."
        row["status"] = "Stopped"


def check_exit(data):
    position = data["position"]
    query = urlencode({"instrument_key": position["instrument"]})
    quotes = up.request("/v2/market-quote/quotes?" + query)
    now = market.now_ist()
    if now.date().isoformat() != position["date"] or now.time() >= CLOSE:
        return
    quote = next((row for row in quotes.values() if row["instrument_token"] == position["instrument"]), {})
    stamp = int(quote.get("last_trade_time") or 0) / 1000
    bids = (quote.get("depth") or {}).get("buy") or []
    if bids and 0 <= now.timestamp() - stamp <= 45:
        best = bids[0]
        if best.get("price", 0) > 0 and best.get("quantity", 0) >= position["lot_size"]:
            close_position(data, best["price"], now)


@lru_cache(maxsize=2)
def warmup(day):
    return up.candles("NIFTY", "5m", 65, include_today=False, through=day).tz_convert(market.IST)


def scan_slot(data, slot):
    now = market.now_ist()
    row = data["days"][slot.date().isoformat()]
    key = slot.isoformat()
    if key in data["scans"] or not 0 <= (now - slot).total_seconds() <= 60:
        return
    if not data["position"]:
        history = warmup(slot.date())
        today = up.candles("NIFTY", "5m", 0).tz_convert(market.IST)
        bars = pd.concat([history, today]).sort_index()
        completed = bars.loc[:slot - BAR]
        if completed.empty or completed.index[-1] != slot - BAR:
            return
        bias, _, _ = rules.trend(completed, slot)
        regime = replay.trend_regime(completed, CONFIG["adx"])
        latest = regime.reindex([slot], method="ffill", tolerance=pd.Timedelta(minutes=14)).iloc[0]
        setup = rules.option_setup("NIFTY", bias, now) if bias != "Neutral" and latest == bias else None
        observed = market.now_ist()
        if not 0 <= (observed - slot).total_seconds() <= 60 or observed.time() >= END:
            return
        if setup:
            data["position"] = {
                "date": row["date"], "entry_at": observed.isoformat(), "signal_at": key,
                "instrument": setup["instrument"], "lot_size": setup["lot_size"], "tick": setup["tick"],
                "entry": setup["entry"], "stop": setup["stop"], "target": setup["targets"][0]["premium"],
            }
    data["scans"].append(key)
    row["scans"] += 1


def run():
    data = read()
    if data is None:
        data = initial(market.now_ist())
        save(data)
    if data["config"] != CONFIG:
        print("Forward paper trial configuration mismatch; worker paused.", flush=True)
        return
    holidays, loaded = set(), None
    persisted = json.dumps(data)
    while True:
        now = market.now_ist()
        try:
            if loaded != now.date():
                holidays = market.holidays()
                loaded = now.date()
            update_calendar(data, now, holidays)
            if not data["halt"]:
                row = data["days"].get(now.date().isoformat())
                if row and row["status"] == "Running":
                    if data["position"]:
                        check_exit(data)
                    if not data["halt"] and START <= now.time() < END:
                        scan_slot(data, pd.Timestamp(now).floor("5min"))
        except (OSError, HTTPError, ValueError, TypeError, KeyError) as error:
            print(f"Forward paper data: {type(error).__name__}", flush=True)
        current = json.dumps(data, allow_nan=False)
        if current != persisted:
            try:
                save(data)
                persisted = current
            except OSError:
                print("Forward paper ledger unavailable; worker stopped.", flush=True)
                return
        if data["halt"] or sum(row["status"] != "Running" for row in data["days"].values()) >= CONFIG["sessions"]:
            return
        time.sleep(5 if START <= now.time() < CLOSE else 20)
