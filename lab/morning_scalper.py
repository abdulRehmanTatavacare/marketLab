"""Local, buy-only NIFTY morning paper monitor and historical candle replay."""
import argparse
from collections import Counter
from datetime import date, time as clock
import gzip
import json
from threading import Lock
from time import sleep
from urllib.error import HTTPError as UpstoxError
from urllib.parse import urlencode

import pandas as pd
from urllib3.exceptions import HTTPError

from sx import market
from . import intraday_setups as rules, setup_replay as replay, upstox_market as up

START, END = clock(9, 15), clock(10, 30)
PLAYBOOKS = ("opening-range-retest", "dow-pullback")
MAX_TRADES = 5
LOSS_LIMIT = 5000
CAPITAL = 500000
JOURNAL = market.DATA / "morning_scalper_paper.json"
REPORT = market.DATA / "morning_scalper_replay.json"
LOCK = Lock()
STATUS = {"note": "Waiting for the local monitor."}
MINUTE = pd.Timedelta(minutes=1)


def signal_cards(minute, stamp):
    structure = rules.dow_structure(minute, stamp, bar_minutes=1)
    signals = (
        ("opening-range-retest", rules.opening_range_retest(minute, stamp, bar_minutes=1)),
        ("dow-pullback", rules.dow_pullback(minute, stamp, structure, structure_label="one-minute")),
    )
    return [{"playbook": name, "bias": bias, "note": note, "indicators": values}
            for name, (bias, note, values) in signals]


def execution_rule(playbook):
    return "opening-range" if playbook == "opening-range-retest" else playbook


def read(path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def snapshot():
    with LOCK:
        return {**STATUS, "journal": read(JOURNAL, {"trades": [], "position": None}),
                "replay": read(REPORT, None), "window": "09:15–10:30 IST", "max_trades": MAX_TRADES,
                "loss_limit": LOSS_LIMIT, "capital": CAPITAL, "email_enabled": False, "signal_timeframe": "1 minute"}


def budget(trades, day):
    today = [trade for trade in trades if trade["date"] == day]
    return max(0, LOSS_LIMIT + min(0, sum(trade["net"] for trade in today))) if len(today) < MAX_TRADES else 0


def check_exit(ledger, now):
    position = ledger["position"]
    deadline = pd.Timestamp(position["deadline"])
    if now >= deadline + MINUTE:
        position["unresolved"] = True
        return "No qualifying fresh exit quote by the deadline. Review the unresolved paper position."
    query = urlencode({"instrument_key": position["instrument"]})
    quotes = up.request("/v2/market-quote/quotes?" + query)
    observed = pd.Timestamp(market.now_ist())
    if observed >= deadline + MINUTE:
        position["unresolved"] = True
        return "No qualifying fresh exit quote by the deadline. Review the unresolved paper position."
    row = next((item for item in quotes.values() if item["instrument_token"] == position["instrument"]), {})
    bids = (row.get("depth") or {}).get("buy") or []
    age = observed.timestamp() - int(row.get("last_trade_time") or 0) / 1000
    lot = position["lot_size"]
    if not bids or not 0 <= age <= 30 or bids[0]["quantity"] < lot or bids[0]["price"] <= 0:
        return "Waiting for a fresh exit bid with one lot of depth."
    bid = bids[0]["price"]
    reason = ("Timed exit" if observed >= deadline else "Stop" if bid <= position["stop"]
              else "T1" if bid >= position["targets"][0]["premium"] else None)
    if reason is None:
        return "One paper position is open."
    fill = round(max(position["tick"], bid - rules.SLIPPAGE), 2)
    fees = rules.fees("NIFTY", position["entry"], lot, now.date(), "buy") + rules.fees("NIFTY", fill, lot, now.date(), "sell")
    ledger["trades"].append({**position, "exit_at": observed.isoformat(), "exit": fill,
                             "reason": reason, "exit_bid": bid, "exit_quote_age_seconds": round(age, 2),
                             "fees": round(fees, 2),
                             "net": round((fill - position["entry"]) * lot - fees, 2)})
    ledger["position"] = None
    return "Paper exit recorded."


def scan(ledger, now):
    stamp = now.floor("min")
    if ledger.get("scan") == stamp.isoformat():
        return None
    if not (remaining := budget(ledger["trades"], now.date().isoformat())):
        return {"note": "Daily paper trade or loss limit reached.", "cards": []}
    minute = up.candles("NIFTY", "1m", 0).tz_convert(market.IST)
    if stamp - MINUTE not in minute.index:
        return {"note": "Waiting for the latest completed NIFTY minute.", "cards": []}
    cards = signal_cards(minute, stamp)
    ledger["scan"] = stamp.isoformat()
    for card in cards:
        if card["bias"] == "Neutral":
            continue
        plan = rules.option_setup("NIFTY", card["bias"], now, execution_rule(card["playbook"]))
        observed = pd.Timestamp(market.now_ist())
        if observed >= stamp + MINUTE or observed.time() >= END:
            return {"note": "Signal expired while checking the option quote.", "cards": []}
        if not plan or plan["risk_per_lot"] > remaining or plan["entry"] * plan["lot_size"] > CAPITAL:
            card.update(bias="Neutral", note=card["note"] + " No contract passed liquidity or paper risk limits.")
            continue
        deadline = observed.replace(hour=10, minute=30, second=0, microsecond=0)
        if card["playbook"] == "dow-pullback":
            deadline = min(deadline, observed + pd.Timedelta(minutes=rules.DOW_HOLD_MINUTES))
        position = {**plan, "playbook": card["playbook"], "entry_at": observed.isoformat(),
                    "date": observed.date().isoformat(), "deadline": deadline.isoformat(),
                    "signal_at": stamp.isoformat(), "signal_expires": (stamp + MINUTE).isoformat()}
        position["signal_timeframe"] = "1 minute"
        position["setup_note"] = card["note"]
        position["indicators"] = card["indicators"]
        ledger["position"] = position
        card["plan"] = position
        break
    for card in cards:
        if "plan" not in card and card["bias"] != "Neutral":
            card.update(bias="Neutral", note="Another playbook took the available paper position.")
    return {"cards": cards, "note": "Paper entry recorded." if ledger["position"] else "Scanning completed candles."}


def run():
    ledger = read(JOURNAL, {"position": None, "trades": []})
    if not JOURNAL.exists():
        replay.save_report(ledger, JOURNAL)
    holiday_date, holidays = None, set()
    while True:
        now = pd.Timestamp(market.now_ist())
        update = None
        before = json.dumps(ledger)
        try:
            if ledger["position"]:
                position = ledger["position"]
                note = ("Paper position requires review before new entries." if position.get("unresolved")
                        else check_exit(ledger, now))
                update = {"note": note, "cards": []}
            elif START <= now.time() < END:
                if holiday_date != now.date():
                    holidays, holiday_date = market.holidays(), now.date()
                if market.is_trading_day(now.date(), holidays):
                    update = scan(ledger, now)
            else:
                update = {"note": "Waiting for the 09:15–10:30 IST cash session.", "cards": []}
        except (OSError, HTTPError, UpstoxError, ValueError, KeyError, TypeError, RuntimeError) as error:
            update = {"note": f"Waiting for market data ({type(error).__name__}).", "cards": []}
        with LOCK:
            if json.dumps(ledger) != before:
                try:
                    replay.save_report(ledger, JOURNAL)
                except OSError:
                    STATUS.update(note="Paper journal is unavailable. The worker stopped.", cards=[])
                    return
            if update:
                STATUS.update(update, as_of=now.isoformat())
        sleep(5 if ledger["position"] or START <= now.time() < END else 15)


def listed_chain(expiry, key):
    url = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
    rows = json.loads(gzip.decompress(market.get(url, 15)))
    contracts = [row for row in rows if row.get("segment") == "NSE_FO"
                 and row.get("underlying_key") == key and row.get("instrument_type") in ("CE", "PE")
                 and pd.Timestamp(row["expiry"], unit="ms", tz="UTC").tz_convert(market.IST).date() == expiry]
    if not contracts:
        raise ValueError("The selected expiry is absent from the active instrument master.")
    return {expiry.isoformat(): (False, [{**row, "expiry": expiry.isoformat()} for row in contracts])}


def run_replay(end, count, listed_expiry=None):
    days = replay.scheduled_sessions(end, count)
    start = days[0]
    minute = up.instrument_candles(up.instrument("NIFTY"), "1m", (end - start).days,
                                   through=end).tz_convert(market.IST)
    chains = listed_chain(listed_expiry, up.instrument("NIFTY")) if listed_expiry else replay.contracts("NIFTY", start, end)
    trades, exclusions, signals = [], Counter(), Counter()
    coverage, triggers = {}, []
    option_access = True
    for day in days:
        expiry = next(key for key in sorted(chains) if key > day.isoformat())
        old, contracts = chains[expiry]
        available = minute.loc[str(day)] if day in set(minute.index.date) else minute.iloc[:0]
        session = available.between_time("09:15", "10:29")
        coverage[day.isoformat()] = len(session)
        blocked_until = None
        for stamp in session.index + MINUTE:
            if stamp.time() >= END or (blocked_until is not None and stamp <= blocked_until):
                continue
            if not (remaining := budget(trades, day.isoformat())):
                break
            for card in signal_cards(available, stamp):
                if card["bias"] == "Neutral":
                    continue
                playbook = card["playbook"]
                signals[playbook] += 1
                triggers.append({"at": stamp.isoformat(), **card})
                if not option_access:
                    continue
                try:
                    option = replay.candidate(contracts, old, expiry, day.isoformat(), day.isoformat(),
                                              card["bias"], card["indicators"]["close"], stamp)
                except (HTTPError, UpstoxError, RuntimeError) as error:
                    if not any(f"HTTP {code}" in str(error) or f"HTTP Error {code}" in str(error) for code in (401, 403)):
                        raise
                    option_access = False
                    exclusions["option_history_unauthorized"] += 1
                    continue
                if not option:
                    exclusions["no_qualifying_contract"] += 1
                    continue
                contract, bars, reference = option
                strategy = execution_rule(playbook)
                lot = int(contract["lot_size"])
                levels = rules.levels("NIFTY", reference, reference, lot,
                                      float(contract["tick_size"]) / 100, day, strategy)
                if not levels or levels["risk_per_lot"] > remaining or levels["entry"] * lot > CAPITAL:
                    exclusions["risk_or_capital"] += 1
                    continue
                result, reason = replay.trade("NIFTY", stamp, contract, bars, reference, 0, strategy,
                                              exit_time=END, strict_minutes=True)
                if result:
                    trades.append({**result, "playbook": playbook, "side": contract["instrument_type"],
                                   "target2": levels["targets"][1]["premium"]})
                    blocked_until = pd.Timestamp(result["exit_at"])
                    break
                exclusions[reason] += 1
                if reason == "missing_exit_candle":
                    blocked_until = stamp.replace(hour=10, minute=30)
                    break
    equity, peak, drawdown = 0, 0, 0
    for trade in trades:
        equity += trade["net"]
        peak = max(equity, peak)
        drawdown = max(drawdown, peak - equity)
    report = {"start": start.isoformat(), "end": end.isoformat(), "coverage": coverage,
              "signals": dict(signals), "triggers": triggers, "exclusions": dict(exclusions), "trades": trades,
              "option_access": option_access, "listed_expiry": listed_expiry.isoformat() if listed_expiry else None,
              "signal_timeframe": "1 minute", "opening_range_minutes": 15,
              "net": round(equity, 2) if option_access else None, "max_drawdown": round(drawdown, 2) if option_access else None,
              "target_hits": sum(trade["reason"] == "Target" for trade in trades),
              "source": "Upstox 1-minute option candle proxy. Historical bid/ask and depth unavailable.",
              "slippage_points": rules.SLIPPAGE, "brokerage_per_order": rules.BROKERAGE}
    replay.save_report(report, REPORT)
    print(json.dumps({key: value for key, value in report.items() if key not in ("trades", "triggers")}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--sessions", type=int, default=5)
    parser.add_argument("--listed-expiry", type=date.fromisoformat, help="Replay only a specified contract expiry from the active instrument master.")
    args = parser.parse_args()
    if args.sessions < 1 or args.end >= market.now_ist().date():
        parser.error("Use at least one completed prior session.")
    if args.listed_expiry and args.listed_expiry <= args.end:
        parser.error("The listed expiry must be after the final replay session.")
    run_replay(args.end, args.sessions, args.listed_expiry)
