"""Transparent IPO screen. Weights and bands are heuristics, with no return calibration."""
from math import log1p


def clamp(value):
    return max(0, min(10, value))


def factor(label, value, score, weight, unit=""):
    return {"label": label, "value": value, "score": round(clamp(score), 2) if score is not None else None,
            "weight": weight, "unit": unit}


def band(label, value, weight, low, high, unit=""):
    score = 10 * (value - low) / (high - low) if value is not None else None
    return factor(label, value, score, weight, unit)


def summarize(factors, required):
    known = [item for item in factors if item["score"] is not None]
    weight = sum(item["weight"] for item in known)
    covered = {item["label"] for item in known}
    return {"coverage": weight * 10,
            "score": round(sum(item["score"] * item["weight"] for item in known) / weight, 1)
            if weight >= 6 and required <= covered else None,
            "factors": factors}


def for_issue(issue, profile):
    if issue["status"] == "LISTED":
        return None
    rows = profile.get("financials", [])
    latest, prior = (rows + [{}, {}])[:2]
    revenue, last_revenue = latest.get("revenue"), prior.get("revenue")
    profit, last_profit = latest.get("pat"), prior.get("pat")
    consecutive = latest and prior and (latest["year"] - prior["year"] == 1)
    margin = 100 * profit / revenue if profit is not None and revenue and revenue > 0 else None
    growth = 100 * (revenue / last_revenue - 1) if consecutive and revenue is not None and last_revenue and last_revenue > 0 else None
    profit_trend = (100 * (profit / last_profit - 1)
                    if consecutive and profit is not None and last_profit and last_profit > 0 else None)
    cash = latest.get("operating_cash")
    cash_margin = 100 * cash / revenue if cash is not None and revenue and revenue > 0 else None
    debt, equity = latest.get("debt"), latest.get("equity")
    leverage = debt / equity if debt is not None and debt >= 0 and equity and equity > 0 else None
    pe = profile.get("issue_pe")
    pe = pe if pe and pe > 0 else None
    gmp = issue.get("implied_pct")
    demand = issue.get("subscription") if issue["status"] != "UPCOMING" else None
    demand_score = 10 * log1p(demand) / log1p(20) if demand is not None and demand >= 0 else None
    board = {"MAINBOARD": 7, "Equity": 7, "SME": 3}.get(issue.get("board"))

    def valuation(weight):
        return band("Issue P/E · absolute, without peers", pe, weight, 55, 12, "×")

    listing = [
        band("Fresh GMP-implied gain", gmp, 3, -10, 30, "%"),
        factor("NSE total subscription", demand, demand_score, 3, "×"),
        factor("Board liquidity proxy", issue.get("board"), board, 1),
        band("Annual net margin", margin, 1, -5, 20, "%"),
        band("Annual revenue growth", growth, 1, -15, 35, "%"),
        valuation(1),
    ]
    short_term = [
        band("Annual net margin", margin, 2, -5, 20, "%"),
        band("Annual revenue growth", growth, 2, -15, 35, "%"),
        band("Annual profit growth · positive base", profit_trend, 1, -25, 45, "%"),
        valuation(2),
        band("Operating cash flow / revenue", cash_margin, 1, -10, 20, "%"),
        band("Debt / equity", leverage, 1, 2, 0, "×"),
        factor("Board liquidity proxy", issue.get("board"), board, 1),
    ]
    return {"listing": summarize(listing, {"Fresh GMP-implied gain", "NSE total subscription"}),
            "short_term": summarize(short_term, {"Annual net margin", "Annual revenue growth"}),
            "provisional": issue["status"] != "CLOSED"}
