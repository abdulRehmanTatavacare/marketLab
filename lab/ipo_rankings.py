"""IPO rankings from reported grey-market premiums, with on-demand issuer financials."""
from datetime import datetime, timedelta
from functools import lru_cache
from html import unescape
from concurrent.futures import ThreadPoolExecutor
import json
import math
import re
import time
from urllib.parse import urlparse

from sx import market
from . import ipo_scores
from .personal_space import current_ipos, IPO_CALENDAR

SOURCE = "https://www.ipomarket.in"
GMP = SOURCE + "/gmp"
LISTED = SOURCE + "/ipo/listed"
FILINGS = "https://www.sebi.gov.in/filings/public-issues.html"
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def number(value):
    try:
        result = float(str(value).replace(",", ""))
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def company_key(value):
    return re.sub(r"\b(?:limited|ltd|ipo)\b|[^a-z0-9]", "", value.lower())


def parse_quotes(page):
    rows = {}
    for payload in re.findall(r"self\.__next_f\.push\((.*?)\)</script>", page, re.S):
        frame = json.loads(payload)
        if len(frame) < 2 or not isinstance(frame[1], str):
            continue
        for record in re.findall(r'\{"id":"[^"]+","slug":"[^"]+"[^{}]+\}', frame[1]):
            if '"ipoType"' not in record:
                continue
            row = json.loads(record)
            slug = row["slug"]
            if SLUG.fullmatch(slug):
                rows[slug] = row
    if not rows:
        raise ValueError("GMP provider format unavailable.")
    return rows.values()


def calendar_date(text):
    for pattern in ("%d %b %Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(text, pattern).date().isoformat()
        except ValueError:
            continue
    return None


def listing_rows(url, *, listed):
    page = market.get(url, 8).decode()
    tables = re.findall(r"<table\b[^>]*>(.*?)</table>", page, re.S)
    if not tables:
        raise ValueError("IPO report table unavailable.")
    result = {}
    for board, table in zip(("MAINBOARD", "SME"), tables):
        for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.S):
            cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S)
            anchor = re.search(r'href="/ipo/([a-z0-9-]+)"[^>]*>(.*?)</a>', cells[0], re.S) if cells else None
            if not anchor or len(cells) < 6:
                continue
            slug, markup = anchor.groups()
            named = re.search(r'title="([^"]+)"', markup)
            name = unescape(named[1]) if named else plain(markup)
            fields = [plain(cell) for cell in cells]
            item = {"slug": slug, "name": name, "board": board}
            if listed:
                item.update(status="LISTED", listing_date=calendar_date(fields[1]),
                            issue_price=number(fields[2].lstrip("₹")),
                            listing_price=number(fields[3].lstrip("₹")),
                            listing_pct=number(fields[4].rstrip("%")), listing_source=url)
            else:
                item.update(open=calendar_date(fields[1]), close=calendar_date(fields[2]),
                            price_band=fields[3], listing_date=calendar_date(fields[5]), calendar_source=url)
            result[slug] = item
    return result


def lifecycle(now, issues):
    today = now.date()
    month = today.replace(day=1)
    cutoff = (today - timedelta(days=6)).isoformat()
    calendar_urls = [SOURCE + day.strftime("/ipo-calendar/%B-%Y").lower()
                     for day in sorted({month, (today - timedelta(days=6)).replace(day=1),
                                        (month + timedelta(days=32)).replace(day=1)})]
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = [pool.submit(listing_rows, LISTED, listed=True),
                 *(pool.submit(listing_rows, url, listed=False) for url in calendar_urls)]
    listed, calendar, warnings = {}, {}, []
    for i, task in enumerate(tasks):
        try:
            (listed if i == 0 else calendar).update(task.result())
        except (OSError, ValueError):
            if i == 0 or calendar_urls[i - 1].endswith(month.strftime("%B-%Y").lower()):
                warnings.append("Some IPO lifecycle data is unavailable.")
    by_slug = {row["slug"]: row for row in issues if row.get("slug")}
    by_name = {company_key(row["name"]): row for row in issues}
    for key, row in calendar.items():
        if key in listed:
            continue
        open_day, close_day = row["open"], row["close"]
        match = by_slug.get(key) or by_name.get(company_key(row["name"]))
        if match:
            if row["listing_date"]:
                match.update(listing_date=row["listing_date"], calendar_source=row["calendar_source"])
            continue
        if open_day and open_day > today.isoformat():
            row["status"] = "UPCOMING"
        elif close_day and cutoff <= close_day < today.isoformat():
            row["status"] = "CLOSED"
        elif open_day and close_day and open_day <= today.isoformat() <= close_day:
            row["status"] = "OPEN"
        else:
            continue
        issues.append(row)
    issues[:] = [row for row in issues if row.get("slug") not in listed and
                 (row["status"] != "CLOSED" or cutoff <= (row.get("close") or "") <= today.isoformat())]
    issues.extend(row for row in listed.values()
                  if cutoff <= (row["listing_date"] or "") <= today.isoformat())
    return warnings


@lru_cache(maxsize=2)
def rankings(_bucket):
    now = market.now_ist()
    warnings = []
    try:
        exchange = {company_key(row["name"]): row for row in current_ipos()["issues"]}
    except (OSError, ValueError, TypeError):
        exchange = {}
        warnings.append("NSE issue feed unavailable.")
    try:
        reported = parse_quotes(market.get(GMP, 8).decode())
    except (OSError, ValueError, KeyError):
        reported = []
        warnings.append("GMP feed unavailable. NSE issues are shown without ranks.")
    issues = []
    for row in reported:
        if row.get("status") not in ("OPEN", "UPCOMING", "CLOSED"):
            continue
        close = (row.get("closeDate") or "")[:10]
        status = "CLOSED" if close and close < now.date().isoformat() else row["status"]
        upper, premium = number(row.get("priceHigh")), number(row.get("gmpPrice"))
        stamp = row.get("recordedAt")
        try:
            age = now - datetime.fromisoformat(stamp)
            fresh = timedelta() <= age <= timedelta(hours=48)
        except (ValueError, TypeError):
            fresh = False
        official = exchange.pop(company_key(row["companyName"]), {})
        eligible = fresh and upper is not None and upper > 0 and premium is not None and upper + premium > 0
        issues.append({"slug": row["slug"], "name": row["companyName"], "board": row.get("ipoType"),
                       "status": status, "open": (row.get("openDate") or "")[:10], "close": close,
                       "upper": upper, "lower": number(row.get("priceLow")), "gmp": premium, "quoted_at": stamp,
                       "quote_state": "Fresh" if eligible else "Older or unavailable",
                       "implied_pct": round(100 * premium / upper, 2) if eligible else None,
                       "implied_price": round(upper + premium, 2) if eligible else None,
                       "subscription": number(official.get("subscription")), "nse_url": official.get("link")})
    for official in exchange.values():
        issues.append({"name": official["name"], "board": official.get("segment"),
                       "status": "OPEN" if official["status"].lower() == "active" else official["status"],
                       "open": official["open"], "close": official["close"], "price_band": official["price"],
                       "nse_url": official["link"], "subscription": number(official.get("subscription"))})
    warnings.extend(lifecycle(now, issues))
    issues.sort(key=lambda row: (row.get("implied_pct") is None, -(row.get("implied_pct") or 0), row["name"]))
    for rank, row in enumerate((row for row in issues if row.get("implied_pct") is not None), 1):
        row["rank"] = rank
    active = [row for row in issues if row["status"] != "LISTED"]
    with ThreadPoolExecutor(max_workers=6) as pool:
        for row, scores in zip(active, pool.map(issue_scores, active)):
            row["scores"] = scores
    return {"issues": issues, "warnings": warnings, "checked_at": now.isoformat(),
            "gmp_source": GMP, "listing_source": LISTED, "calendar": IPO_CALENDAR, "filings": FILINGS}


def snapshot():
    return rankings(int(time.time() // 300))


def plain(html):
    return " ".join(unescape(re.sub(r"<!--.*?-->|<[^>]+>", " ", html)).split())


def section(page, name):
    found = re.search(rf'<section\b[^>]*\bid="sec-{name}"[^>]*>(.*?)</section>', page, re.S)
    return found[1] if found else ""


def parse_profile(page):
    financials = []
    table = section(page, "financials-table")
    headers = [plain(value).lower() for value in re.findall(r"<th\b[^>]*>(.*?)</th>", table, re.S)]
    optional = {"operating_cash": ("operating cash flow", "cash flow from operations"),
                "debt": ("total borrowing", "total debt"), "equity": ("total equity", "net worth")}
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.S):
        cells = [plain(c) for c in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S)]
        if len(cells) >= 3 and re.fullmatch(r"FY\s*\d{2,4}", cells[0], re.I):
            year = int(re.search(r"\d+", cells[0])[0])
            item = {"period": cells[0], "year": year + 2000 if year < 100 else year,
                    "revenue": number(cells[1]), "pat": number(cells[2])}
            if len(headers) == len(cells):
                for field, labels in optional.items():
                    column = next((i for i, name in enumerate(headers) if name.startswith(labels)), None)
                    if column is not None:
                        item[field] = number(cells[column])
            financials.append(item)
    financials.sort(key=lambda row: row["year"], reverse=True)
    match = re.search(r'Issue P/E</p>\s*<p\b[^>]*>(.*?)</p>', section(page, "valuation"), re.S)
    pe = number(plain(match[1]).rstrip("x")) if match else None
    prospects = []
    for href in re.findall(r'<a\b[^>]*href="([^"]+)"', section(page, "documents")):
        url = unescape(href)
        parts = urlparse(url)
        if parts.scheme == "https" and parts.hostname in {"nsearchives.nseindia.com", "www.sebi.gov.in", "www.bseindia.com"}:
            prospects.append(url)
    insights = []
    if financials:
        recent = financials[0]
        revenue, profit = recent["revenue"], recent["pat"]
        if revenue and revenue > 0 and profit is not None:
            insights.append(f"{recent['period']} net margin was {100 * profit / revenue:+.1f}%.")
        if len(financials) > 1:
            prior = financials[1]
            if revenue is not None and prior["revenue"] and prior["revenue"] > 0:
                insights.append(f"Annual revenue changed {100 * (revenue / prior['revenue'] - 1):+.1f}% year on year.")
            if profit is not None and prior["pat"] is not None and profit > 0 > prior["pat"]:
                insights.append("The issuer moved from a loss to a profit. Check whether the improvement is recurring.")
        if profit is not None and profit < 0:
            insights.append("The latest full fiscal year was loss-making.")
    return {"financials": financials[:3], "issue_pe": pe, "insights": insights,
            "prospectus": next(iter(prospects), None)}


@lru_cache(maxsize=64)
def profile(slug, _bucket):
    if not SLUG.fullmatch(slug) or len(slug) > 100:
        raise ValueError("Invalid IPO profile.")
    url = SOURCE + "/ipo/" + slug
    page = market.get(url, 8).decode()
    return {**parse_profile(page), "source": url, "filings": FILINGS}


def issue_scores(issue):
    financials = {}
    if issue.get("slug"):
        try:
            financials = profile(issue["slug"], int(time.time() // 3600))
        except (OSError, ValueError):
            pass
    return ipo_scores.for_issue(issue, financials)
