"""Exchange corporate calendars and selected official macro releases."""
import re
import time
from datetime import datetime, timedelta
from functools import lru_cache
from urllib.parse import urlencode

from . import market

NSE = "https://www.nseindia.com"
ACTIONS = NSE + "/companies-listing/corporate-filings-actions"
MEETINGS = NSE + "/companies-listing/corporate-filings-board-meetings"
FED = "https://www.federalreserve.gov/newsevents/2026-december.htm"
BLS = "https://www.bls.gov/schedule/2026/12_sched_list.htm"
RBI = "https://rbi.org.in/scripts/BS_PressReleaseDisplay.aspx?prid=62422"
RBI_MINUTES = "https://www.rbi.org.in/scripts/bs_pressreleasedisplay.aspx/BS_PressReleaseDisplay.aspx?prid=64116"
MOSPI = "https://www.mospi.gov.in/uploads/documents/releaseCalender/1779709510470-ADVANCE%20RELEASE%20CALENDAR%202026-27%20Updated%2025.05.2026.pdf"

MACRO = [
    ("2026-12-09", "2026-12-09T14:00:00-05:00", "US Federal Reserve decision", "Federal Reserve", FED,
     "A more hawkish decision can lift US yields and the dollar, weighing on risk appetite in India. A softer decision can have the opposite effect."),
    ("2026-12-10", "2026-12-10T08:30:00-05:00", "US CPI", "US Bureau of Labor Statistics", BLS,
     "An inflation surprise can reprice US rate expectations. A stronger dollar and higher yields can pressure Indian equities and the rupee."),
    ("2026-12-12", None, "India CPI · November", "MoSPI advance release calendar", MOSPI,
     "Higher-than-expected inflation can reduce the scope for rate cuts and weigh on rate-sensitive shares. Check MoSPI for the final release schedule."),
    ("2026-12-15", "2026-12-15T08:30:00-05:00", "US PPI", "US Bureau of Labor Statistics", BLS,
     "A large producer-price surprise can move US yields and the dollar, which can spill into Indian equities at the next session."),
    ("2026-12-18", None, "RBI MPC minutes", "Reserve Bank of India", RBI_MINUTES,
     "The votes and discussion can change expectations for the next policy move. Banks, NBFCs and real estate are particularly rate-sensitive."),
    ("2027-02-03", None, "RBI MPC meeting · February 3–5", "Reserve Bank of India", RBI,
     "The decision and guidance can move Indian yields, the rupee and rate-sensitive sectors. Market direction depends on the surprise versus expectations."),
]
# Filing evidence attached to the exact announced record date.
DIVIDEND_FILINGS = {
    ("STEELCITY", "2026-12-09"): ("https://nsearchives.nseindia.com/corporate/STEELCITY_27112026130633_Outcome.pdf",
                                  None, "2026-11-27"),
    ("PATANJALI", "2026-12-11"): ("https://nsearchives.nseindia.com/corporate/RUCHI_26112026153354_Outcome.pdf",
                                 "2026-12-25", "2026-11-26"),
}


def nse_date(value):
    try:
        return datetime.strptime(value, "%d-%b-%Y").date()
    except (TypeError, ValueError):
        return None


@lru_cache(maxsize=8)
def exchange_rows(endpoint, today, days, _refresh):
    query = urlencode({"index": "equities", "from_date": today.strftime("%d-%m-%Y"),
                       "to_date": (today + timedelta(days=days)).strftime("%d-%m-%Y")})
    rows = market.get_json(f"{NSE}/api/{endpoint}?{query}", 8)
    if not isinstance(rows, list):
        raise ValueError("NSE did not return a corporate calendar.")
    return rows


def impact(text):
    text = text.lower()
    if any(word in text for word in ("inflation", "rbi", "repo rate", "monetary", "interest rate")):
        return "Changes to rate expectations can move yields, the rupee and rate-sensitive sectors. Watch how the announcement differs from expectations."
    if any(word in text for word in ("results", "earnings", "financial results", "revenue", "quarterly")):
        return "A large earnings or guidance surprise can move the company and its peers. The market reaction depends on what was already priced in."
    if "dividend" in text:
        return "Payout changes can affect income expectations for the stock. The share price can adjust when the dividend entitlement goes ex."
    if any(word in text for word in ("buyback", "buy back", "bonus", "split")):
        return "The terms can affect sentiment, liquidity and the quoted price for this stock. Review the filing for size, timing and eligibility."
    if any(word in text for word in ("tariff", "oil", "crude", "dollar", "rupee", "trade deal")):
        return "Watch the response in the rupee, commodity prices and exposed sectors. The impact depends on the size and direction of the change."
    return "Watch the affected stock or sector for follow-through. The headline alone gives limited evidence about broader market direction."


def upcoming(now):
    today = now.date()
    entries = [{"date": day, "time": stamp, "title": title, "source": publisher, "link": link,
                "impact": effect, "tag": "MACRO"}
               for day, stamp, title, publisher, link, effect in MACRO
               if day >= today.isoformat() and (not stamp or datetime.fromisoformat(stamp) >= now)]
    notes = []
    try:
        meetings = exchange_rows("corporate-board-meetings", today, 45, int(time.time() // 900))
    except (OSError, ValueError):
        meetings = []
        notes.append("NSE board calendar is temporarily unavailable.")
    seen = set()
    for meeting in meetings:
        day = nse_date(meeting.get("bm_date"))
        symbol = meeting.get("bm_symbol")
        purpose = " ".join(str(meeting.get(field) or "") for field in ("bm_purpose", "bm_desc")).lower()
        tags = [label for pattern, label in ((r"financial results|quarterly results", "Results"),
                (r"dividend", "Dividend"), (r"buy\s?back", "Buyback"), (r"bonus|split", "Capital action"))
                if re.search(pattern, purpose)]
        if not day or day < today or not symbol or not tags or (day, symbol, tuple(tags)) in seen:
            continue
        seen.add((day, symbol, tuple(tags)))
        label = " / ".join(tags)
        entries.append({"date": day.isoformat(), "time": None, "title": f"{symbol} · Board meeting on {label.lower()}",
                        "source": "NSE board intimation", "link": meeting.get("attachment") or MEETINGS,
                        "impact": impact(label) + " Any proposal is subject to the board outcome.", "tag": "BOARD"})
    entries.sort(key=lambda row: (datetime.fromisoformat(row["time"]).astimezone(market.IST).date().isoformat()
                                 if row["time"] else row["date"], row["time"] is None, row["time"] or "", row["title"]))
    return {"events": entries, "notes": notes}


def dividends(today):
    rows = exchange_rows("corporates-corporateActions", today, 90, int(time.time() // 900))
    holidays = market.holidays()
    out = []
    for row in rows:
        subject = row.get("subject") or ""
        ex_date = nse_date(row.get("exDate"))
        if not ex_date or ex_date < today or "dividend" not in subject.lower():
            continue
        last_buy = ex_date - timedelta(days=1)
        while not market.is_trading_day(last_buy, holidays):
            last_buy -= timedelta(days=1)
        record = nse_date(row.get("recDate"))
        filing, pay_by, declared = DIVIDEND_FILINGS.get((row["symbol"], str(record)), (ACTIONS, None, None))
        amount = re.search(r"(?:₹|\bRs\.?|\bRe\.?)\s*(\d+(?:\.\d+)?)", subject, re.I)
        out.append({"symbol": row["symbol"], "name": row.get("comp"), "subject": subject,
                    "amount": float(amount[1]) if amount else None, "ex_date": str(ex_date),
                    "record_date": record.isoformat() if record else None, "last_buy": str(last_buy),
                    "sell_from": str(ex_date), "pay_by": pay_by, "declared": declared, "link": filing})
    return {"dividends": sorted(out, key=lambda row: (row["ex_date"], row["symbol"])),
            "source": ACTIONS, "as_of": market.now_ist().isoformat()}
